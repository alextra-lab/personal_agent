// Secret redaction for the Hermes log shipper (FRE-1854, design D3 layer 2).
//
// This is a port of src/personal_agent/telemetry/redaction.py, so that Hermes data gets the same
// treatment as Seshat data: the same 13 detectors, in the same order, with the same marker
// `[REDACTED:<name>]`. Filebeat cannot import Python. RE2 `replace` cannot express the guards of
// the Python source (safe values, length rules, callbacks), so the script processor (goja) does it.
//
// Rules for the port (measured in Filebeat 8.19.0, design M18):
//   - goja has lookahead and backreferences. It has NO lookbehind, possessive quantifier or atomic
//     group. Where Python is possessive, this file reads the same text with a bounded greedy form,
//     and where it needs a look behind it reads the run of characters once.
//   - Every repetition is bounded as in the Python source, so the time is linear in the line.
//   - tests/scripts/test_filebeat_hermes_parity.py runs the same corpus through `redact_text` and
//     through this file in the real Filebeat. The two outputs must be equal. It also fails when
//     redaction.py gains a detector that the table DETECTORS below lacks.
//
// A second rule is not a secret rule: a signal-cli RPC error line (the two log templates of the
// Signal adapter) holds text that signal-cli wrote, and that text can hold an account UUID with no
// label. Only there, every UUID goes (owner's decision, design O8). No UUID is removed anywhere else.

var MIN_SCAN_LENGTH = 6;

var SAFE_WORDS = {
  changeme: 1, redacted: 1, none: 1, "null": 1, "true": 1, "false": 1, password: 1, secret: 1,
  token: 1, your_password: 1, "your-password": 1, bearer: 1, basic: 1
};
var SAFE_PREFIXES = ["os.environ", "os.getenv", "environ[", "getenv(", "process.env", "$", "{", "<",
  "[REDACTED:", "%("];
var SAFE_EXAMPLE_PREFIXES = ["example", "your", "placeholder", "dummy", "sample", "xxx"];
var SCHEMA_WORDS = {
  string: 1, text: 1, str: 1, int: 1, integer: 1, "float": 1, number: 1, "boolean": 1, bool: 1,
  object: 1, array: 1, any: 1, type: 1, value: 1, input: 1, hidden: 1, required: 1, optional: 1
};

function trim(s) {
  return s.replace(/^\s+|\s+$/g, "");
}

function startsWithAny(s, list) {
  for (var i = 0; i < list.length; i++) {
    if (s.indexOf(list[i]) === 0) {
      return true;
    }
  }
  return false;
}

function isSafeValue(value) {
  var s = trim(value);
  if (!s) {
    return true;
  }
  var lowered = s.toLowerCase();
  if (SAFE_WORDS.hasOwnProperty(lowered)) {
    return true;
  }
  if (startsWithAny(s, SAFE_PREFIXES)) {
    return true;
  }
  return startsWithAny(lowered, SAFE_EXAMPLE_PREFIXES);
}

function marker(name) {
  return "[REDACTED:" + name + "]";
}

// Replace the last occurrence of `secret` in `whole` (the capture group sits at the end of the
// match in every detector that uses it, or its text does not occur earlier in the match).
function replaceGroup(name, whole, secret, groupOffset) {
  return whole.substring(0, groupOffset) + marker(name) + whole.substring(groupOffset + secret.length);
}

function replaceAll(name) {
  return function () {
    return marker(name);
  };
}

// The offset of group `index` inside the match: the groups of the detectors below do not repeat
// inside their own match, except where the caller passes the offset itself.
function groupDetector(name, index, accept, suffixIndex) {
  return function () {
    var a = arguments;
    var whole = a[0];
    var secret = a[index];
    if (suffixIndex && endsInSkipWord(a[suffixIndex])) {
      return whole;
    }
    if (secret === undefined || isSafeValue(secret) || (accept && !accept(secret, a))) {
      return whole;
    }
    // Both text forms (`password=x`, `--password x`) put the secret after the key word, and the
    // key word does not hold the secret text, so the last occurrence is the group.
    return replaceGroup(name, whole, secret, whole.lastIndexOf(secret));
  };
}

function looksLikeBase64Credential(value) {
  return /[0-9+\/=]/.test(value);
}

// basic_auth: Python reads `([A-Za-z0-9+/]{16,4096}+={0,2}+)(?!@)`, possessive. RE2 (the first engine
// that goja tries) caps a repeat at 1000, so this reads `{16,}` and applies the cap of 4096 here. A
// following `@` rejects the match (the email detector takes that text).
function basicAuth(whole, run, equals, offset, text) {
  if (text.charAt(offset + whole.length) === "@") {
    return whole;
  }
  var capped = run.length > 4096;
  var secret = capped ? run.substring(0, 4096) : run + equals;
  if (isSafeValue(secret) || !looksLikeBase64Credential(secret)) {
    return whole;
  }
  var prefix = whole.substring(0, whole.length - run.length - equals.length);
  return prefix + marker("basic_auth") + (capped ? run.substring(4096) + equals : "");
}

function pairValueIsSecret(keyword, value) {
  var word = keyword.toLowerCase().replace(/-/g, "_");
  if (word === "token") {
    return value.length >= 16 && /[0-9]/.test(value);
  }
  if (word.indexOf("secret") === 0 || word.indexOf("api") === 0 || word.indexOf("access") === 0) {
    return value.length >= 8;
  }
  return value.length >= 4 && !SCHEMA_WORDS.hasOwnProperty(trim(value).toLowerCase());
}

function credentialPair() {
  var a = arguments;
  var whole = a[0];
  var value = a[4] !== undefined ? a[4] : a[6];
  if (endsInSkipWord(a[2])) {
    return whole;
  }
  if (value === undefined || isSafeValue(value) || !pairValueIsSecret(a[1], value)) {
    return whole;
  }
  // The value starts after the key word, the suffix run, the optional quote or bracket, the
  // separator and the quote.
  var at = whole.indexOf(value, a[1].length + a[2].length);
  return replaceGroup("credential_pair", whole, value, at);
}

// jwt: each run of token characters is read once and cut at its dots (see `_redact_jwt_run`).
function jwtStart(part, afterWordChar) {
  var position = part.indexOf("eyJ");
  while (position !== -1) {
    if (part.length - position - 3 < 8) {
      return -1;
    }
    if ((position === 0 && !afterWordChar) || (position > 0 && part.charAt(position - 1) === "-")) {
      return position;
    }
    position = part.indexOf("eyJ", position + 1);
  }
  return -1;
}

function redactJwt(text) {
  if (text.indexOf("eyJ") === -1) {
    return text;
  }
  return text.replace(/[A-Za-z0-9_.\-]+/g, function (run, offset, whole) {
    if (run.indexOf("eyJ") === -1) {
      return run;
    }
    var before = offset > 0 ? whole.charAt(offset - 1) : "";
    var parts = run.split(".");
    var out = [];
    var index = 0;
    var changed = false;
    while (index < parts.length) {
      if (index + 2 < parts.length && parts[index + 1].length >= 8 && parts[index + 2].length >= 8) {
        var afterWord = index === 0 && before !== "" && /\w/.test(before);
        var start = jwtStart(parts[index], afterWord);
        if (start >= 0) {
          out.push(parts[index].substring(0, start) + marker("jwt"));
          index += 3;
          changed = true;
          continue;
        }
      }
      out.push(parts[index]);
      index++;
    }
    return changed ? out.join(".") : run;
  });
}

// private_key: three forms, tried in this order (see the Python source). Read marker by marker.
var KEY_BEGIN_SOURCE = "-----BEGIN [A-Z ]{0,30}PRIVATE KEY-----";
var KEY_END_SOURCE = "-----END [A-Z ]{0,30}PRIVATE KEY-----";
var KEY_BODY_MAX = 65536;

// Form 3 of the key, read in code and not with one regular expression. The Python source uses
// possessive loops, and goja has none. A regular expression with a loop in a loop (the header
// lines inside `(...)*`) backtracks exponentially on a run of `DEK-Info:` (CodeQL js/redos).
// Here each position is read once, so the time is linear in the length of the text.
function separatorLength(text, index) {
  // One unit of `\s|\\[nr]`: a white space character, or a backslash and n or r. 0: none.
  if (index >= text.length) {
    return 0;
  }
  var ch = text.charAt(index);
  if (/\s/.test(ch)) {
    return 1;
  }
  if (ch === "\\" && index + 1 < text.length) {
    var next = text.charAt(index + 1);
    if (next === "n" || next === "r") {
      return 2;
    }
  }
  return 0;
}

function skipSeparators(text, index) {
  var length = separatorLength(text, index);
  while (length > 0) {
    index += length;
    length = separatorLength(text, index);
  }
  return index;
}

function base64RunEnd(text, index) {
  while (index < text.length && /[A-Za-z0-9+\/]/.test(text.charAt(index))) {
    index++;
  }
  return index;
}

function paddingEnd(text, index, most) {
  var count = 0;
  while (count < most && index + count < text.length && text.charAt(index + count) === "=") {
    count++;
  }
  return index + count;
}

function headerEnd(text, index) {
  // `(?:Proc-Type|DEK-Info):[^\r\n\\]{0,200}`: the end of the header at `index`, or -1.
  var names = ["Proc-Type:", "DEK-Info:"];
  for (var n = 0; n < names.length; n++) {
    if (text.substr(index, names[n].length) === names[n]) {
      var end = index + names[n].length;
      var limit = Math.min(text.length, end + 200);
      while (end < limit && !/[\r\n\\]/.test(text.charAt(end))) {
        end++;
      }
      return end;
    }
  }
  return -1;
}

// The length of the key text at the start of `text` (header lines, a body of 24 or more base64
// characters, more lines of 16 or more, a short last line that ends with `=`), or -1.
function keyTailLength(text) {
  var at = 0;
  while (true) {
    var skipped = skipSeparators(text, at);
    var header = headerEnd(text, skipped);
    if (header !== -1) {
      at = header;
    } else if (skipped !== at) {
      at = skipped;
    } else {
      break;
    }
  }
  var bodyEnd = base64RunEnd(text, at);
  if (bodyEnd - at < 24) {
    return -1;
  }
  at = paddingEnd(text, bodyEnd, 2);
  while (true) {
    var lineStart = skipSeparators(text, at);
    if (lineStart === at) {
      break;
    }
    var lineEnd = base64RunEnd(text, lineStart);
    if (lineEnd - lineStart < 16) {
      break;
    }
    at = paddingEnd(text, lineEnd, 2);
  }
  var lastStart = skipSeparators(text, at);
  if (lastStart !== at) {
    var lastEnd = base64RunEnd(text, lastStart);
    if (lastEnd - lastStart <= 62) {
      var padded = paddingEnd(text, lastEnd, 2);
      if (padded > lastEnd && (padded === text.length || separatorLength(text, padded) > 0)) {
        at = padded;
      }
    }
  }
  return at;
}

function redactPrivateKey(text) {
  if (text.indexOf("PRIVATE KEY-----") === -1) {
    return text;
  }
  var begin = new RegExp(KEY_BEGIN_SOURCE, "g");
  var end = new RegExp(KEY_END_SOURCE, "g");
  var out = "";
  var copied = 0;
  var found;
  var from = 0;
  // The searches for the next END and the next BEGIN marker are cached, so that a text with many
  // markers is read once (the Python source bounds each scan; a cache gives the same time here).
  var endAt = -2;      // index of the cached END marker; -1: none after the body start; -2: nothing cached
  var endLength = 0;
  var beginAt = -2;
  while (true) {
    begin.lastIndex = from;
    found = begin.exec(text);
    if (found === null) {
      break;
    }
    var start = found.index;
    var bodyStart = start + found[0].length;
    // The next key marker after the body start bounds forms 1 and 2.
    if (beginAt === -2 || (beginAt !== -1 && beginAt < bodyStart)) {
      begin.lastIndex = bodyStart;
      var next = begin.exec(text);
      beginAt = next === null ? -1 : next.index;
    }
    var nextBegin = beginAt;
    if (endAt === -2 || (endAt !== -1 && endAt < bodyStart)) {
      end.lastIndex = bodyStart;
      var closing = end.exec(text);
      endAt = closing === null ? -1 : closing.index;
      endLength = closing === null ? 0 : closing[0].length;
    }
    var matchEnd = -1;
    // Form 1: BEGIN, a body that holds no other BEGIN marker (at most 64 KiB), END (the first END).
    if (endAt !== -1 && endAt - bodyStart <= KEY_BODY_MAX && (nextBegin === -1 || nextBegin > endAt)) {
      matchEnd = endAt + endLength;
    } else if (nextBegin !== -1 && nextBegin - bodyStart <= KEY_BODY_MAX) {
      // Form 2: a key cut before a second one: up to the next marker (the marker stays).
      matchEnd = nextBegin;
    } else {
      // Form 3: no END and no later marker: the header and the body (the text after it stays).
      var tailLength = keyTailLength(text.substring(bodyStart, bodyStart + KEY_BODY_MAX + 4096));
      if (tailLength !== -1) {
        out += text.substring(copied, start) + marker("private_key");
        copied = bodyStart + tailLength;
        from = copied;
        continue;
      }
    }
    if (matchEnd === -1) {
      from = start + 1;
      continue;
    }
    out += text.substring(copied, start) + marker("private_key");
    copied = matchEnd;
    from = matchEnd;
  }
  return out + text.substring(copied);
}

// The last words of a key that mark a value that is not a secret (FRE-1855): the list of
// `_NOT_A_SECRET_SUFFIX` in redaction.py, word for word. A key that ends in one of them
// (`token_count`, `api_key_name`, `PASSWORD_FILE`, `token_prefix`) holds a count, a name, a place, a
// time or a derived value. Only the LAST word counts: `PASSWORD_FOR_MIGRATIONS` is a credential.
// The guard of filebeat-hermes.yml is generated from this list.
var NOT_A_SECRET_SUFFIX = [
  "age", "at", "bound", "budget", "bytes", "cap", "ceiling", "chars", "count", "counts", "days",
  "description", "digest", "dir", "enabled", "endpoint", "env", "estimate", "expires", "expiry",
  "file", "fingerprint", "floor", "format", "hash", "header", "host", "hours", "id", "ids",
  "idx", "index", "interval", "kid", "kind", "label", "length", "limit", "limits", "location",
  "max", "min", "minutes", "mode", "ms", "name", "names", "num", "number", "path", "policy",
  "prefix", "rate", "ratio", "ref", "rotation", "scope", "scopes", "score", "sec", "seconds",
  "secs", "sha", "size", "source", "state", "status", "timeout", "total", "ttl", "type", "uri",
  "url", "usage", "version"
];

// Up to 16 suffix words after a credential word (`_SUFFIX_RUN` in redaction.py). Each word starts
// with `_` or `-`. One definition for `credential_assignment` and `credential_pair`, which capture
// the run and ask `endsInSkipWord` about it (RE2 has no look-behind). The mapping rule of
// redaction.py (`_CREDENTIAL_KEY`) has no part here: the script reads text, not fields.
var SUFFIX_RUN = "(?:[_-][a-z0-9]+){0,16}";

// True when the last word of a suffix run is one of NOT_A_SECRET_SUFFIX (the run may be empty).
function endsInSkipWord(suffix) {
  if (!suffix) {
    return false;
  }
  var words = suffix.split(/[_-]/);
  return NOT_A_SECRET_SUFFIX.indexOf(words[words.length - 1].toLowerCase()) !== -1;
}

// The ordered detector table. The first element of each row is the detector name. The parity test
// reads the names from here, so keep one name per row at the start of the row. `null` in the
// second position means that the detector has its own function (listed in `OWN`).
var DETECTORS = [
  ["private_key", null, null],
  ["aws_access_key", /\b(?:AKIA|ASIA)[0-9A-Z]{16}\b/g, replaceAll("aws_access_key")],
  ["jwt", null, null],
  ["github_pat", /\bgh[pousr]_[A-Za-z0-9]{20,}\b/g, replaceAll("github_pat")],
  ["slack_token", /\bxox[abposr]-[A-Za-z0-9-]{10,}\b/g, replaceAll("slack_token")],
  // `pk_` with an underscore is the form of a Nextbit key (FRE-2047); the 24-character tail keeps
  // `pk_id` and `pk_users` out.
  ["api_key", /\b(?:(?:sk|pk|rk)-[A-Za-z0-9_-]{16,}|pk_[A-Za-z0-9_-]{24,})\b/g, replaceAll("api_key")],
  ["connection_string", /\b[a-zA-Z][a-zA-Z0-9+.-]{0,31}:\/\/[^\s:\/@]+:([^\s@\/]+)@/g,
    groupDetector("connection_string", 1)],
  ["credential_flag",
    /--[a-z-]{0,40}(?:password|passwd|secret|api-?key|token|access-?key)[=\s]+(['"]?)([^\s'"]{4,})\1/gi,
    groupDetector("credential_flag", 2)],
  ["credential_assignment",
    // The suffix run is group 1, the quote group 2 and the value group 3 (FRE-1855).
    new RegExp(
      "(?:password|passwd|pwd|secret|api[_-]?key|apikey|token|access[_-]?key)" +
      "(" + SUFFIX_RUN + ")" +
      "\\s*[:=]\\s*(['\"]?)([^\\s'\",;)}\\]]{4,})\\2", "gi"),
    groupDetector("credential_assignment", 3, null, 1)],
  ["bearer_token", /\bbearer\s+(?=[^\s'",;)}\[\]]*\d)([^\s'",;)}\[\]]{16,})/gi,
    groupDetector("bearer_token", 1)],
  ["basic_auth", /\bbasic\s+([A-Za-z0-9+\/]{16,})(={0,2})/gi, basicAuth],
  ["credential_pair",
    // The suffix run is group 2 (FRE-1855). The plain form has the quote in group 3 and the value in
    // group 4, the escaped form the quote in group 5 and the value in group 6.
    new RegExp(
      "(password|passwd|pwd|secret_?key|secret|api[_-]?key|apikey|access[_-]?key|token)" +
      "(" + SUFFIX_RUN + ")" +
      "(?:(?:['\"]\\]?)?\\s*[:=]\\s*(['\"])((?:\\\\.|(?!\\3)[^\\\\\\n]){4,})\\3" +
      "|\\\\['\"]\\]?\\s*[:=]\\s*\\\\(['\"])((?:(?!\\\\\\5)[^\\n]){4,})\\\\\\5)", "gi"),
    credentialPair],
  ["email", /[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b/g, replaceAll("email")]
];

var OWN = {private_key: redactPrivateKey, jwt: redactJwt};

// ---- The extra passes of FRE-1800 -----------------------------------------------------------------
//
// They stand AFTER the detector table, as `_EXTRA_PASSES` does in redaction.py, and give the same marker
// names. The detectors of the table are unchanged, so what they remove is gone before an extra pass
// reads the text. A match that an extra pass keeps (a safe value, a skip word, a port) does not hide a
// later one: the search goes on at the start of the value and not at the end of the match, and every
// pattern is bounded or ends at the end of the text. They are not rows of DETECTORS, because the
// parity test reads the names of that table (FRE-1854). Their white space is explicit: Python `\s`
// holds U+001C to U+001F and U+0085, ECMAScript `\s` holds U+FEFF, and the two files must read the same.
var WS = "\\t\\n\\v\\f\\r \\x1c-\\x1f\\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000\\ufeff";
var WS_CHAR = new RegExp("^[" + WS + "]$");
var NOT_PASSWORD = WS + "@'\"`,;(){}<>\\[\\]";

// `scheme://:PASSWORD@host`: an empty user name. The password may hold `/` (256 characters after the
// first one at most).
var EMPTY_USER_ADDRESS = new RegExp(
  "\\b[a-zA-Z][a-zA-Z0-9+.-]{0,31}://:" +
  "([^" + NOT_PASSWORD + "/]{1,512}(?:/[^" + NOT_PASSWORD + "]{0,256})?)@", "g");

// A value cut before its closing quote at the end of the text: one run with no white space and no
// quote of its own kind (four characters at least).
var CUT_ASSIGNMENT = new RegExp(
  "(password|passwd|pwd|secret|api[_-]?key|apikey|token|access[_-]?key)" +
  "(" + SUFFIX_RUN + ")" +
  "[" + WS + "]*[:=][" + WS + "]*(['\"])((?:(?!\\3)[^" + WS + "]){4,})[" + WS + "]*$", "gi");
var CUT_FLAG = new RegExp(
  "--[a-z-]{0,40}(?:password|passwd|secret|api-?key|token|access-?key)[=" + WS + "]+" +
  "(['\"])((?:(?!\\1)[^" + WS + "]){4,})[" + WS + "]*$", "gi");
var CUT_PAIR = new RegExp(
  "(password|passwd|pwd|secret_?key|secret|api[_-]?key|apikey|access[_-]?key|token)" +
  "(" + SUFFIX_RUN + ")" +
  "(?:(?:['\"]\\]?)?[" + WS + "]*[:=][" + WS + "]*(['\"])((?:(?!\\3)[^" + WS + "]){4,})" +
  "|\\\\['\"]\\]?[" + WS + "]*[:=][" + WS + "]*\\\\(['\"])((?:(?!\\\\\\5)[^" + WS + "]){4,}))" +
  "[" + WS + "]*$", "gi");

// The head of an assignment value, up to `&`, a quote or a terminator.
var VALUE_HEAD = new RegExp(
  "(password|passwd|pwd|secret|api[_-]?key|apikey|token|access[_-]?key)" +
  "(" + SUFFIX_RUN + ")" +
  "[" + WS + "]*[:=][" + WS + "]*(['\"]?)([^" + WS + "'\",;)}\\]&]*)", "gi");

// The old assignment pattern and its callback. goja has no sticky flag, so the pattern is anchored with
// `^` and read on the window of the match: from the key to the next white space (the value cannot
// run past it), so the cost of a read is the size of the match.
var ASSIGNMENT_ROW = null;
for (var r = 0; r < DETECTORS.length; r++) {
  if (DETECTORS[r][0] === "credential_assignment") {
    ASSIGNMENT_ROW = DETECTORS[r];
  }
}
var ASSIGNMENT_ANCHORED = new RegExp("^(?:" + ASSIGNMENT_ROW[1].source + ")", "i");
var ES_SPACE = /\s/;

// The number of white space characters at the end of a text.
function trailingSpace(text) {
  var n = 0;
  while (n < text.length && WS_CHAR.test(text.charAt(text.length - 1 - n))) {
    n++;
  }
  return n;
}

// One extra pass. `decide(m, text)` gives [replacement, end of the span] or null (keep the match);
// `resumeAt(m)` gives where the search goes on after a kept match.
function extraPass(re, text, decide, resumeAt) {
  var parts = [];
  var copied = 0;
  var position = 0;
  for (;;) {
    re.lastIndex = position;
    var m = re.exec(text);
    if (m === null) {
      break;
    }
    var decision = decide(m, text);
    if (decision === null) {
      position = resumeAt(m);
      continue;
    }
    parts.push(text.substring(copied, m.index));
    parts.push(decision[0]);
    copied = decision[1];
    position = decision[1];
  }
  parts.push(text.substring(copied));
  return parts.join("");
}

// The end of the value of a cut match: the match ends with the value and white space.
function cutValueEnd(m) {
  return m.index + m[0].length - trailingSpace(m[0]);
}

function cutDecision(m, value, name) {
  var end = cutValueEnd(m);
  var start = end - value.length;
  return [text0(m, start) + marker(name), end];
}

function text0(m, start) {
  return m[0].substring(0, start - m.index);
}

function decideEmptyUserAddress(m) {
  var password = m[1];
  var slash = password.indexOf("/");
  if (slash !== -1) {
    var head = password.substring(0, slash);
    if (/^[0-9]+$/.test(head) || /[:\[\]]/.test(head)) {
      return null;
    }
  }
  if (/^[0-9]{1,5}$/.test(password) || isSafeValue(password)) {
    return null;
  }
  return [m[0].substring(0, m[0].length - 1 - password.length) + marker("connection_string") + "@",
    m.index + m[0].length];
}

function decideCutFlag(m) {
  if (isSafeValue(m[2])) {
    return null;
  }
  return cutDecision(m, m[2], "credential_flag");
}

function decideCutAssignment(m) {
  if (endsInSkipWord(m[2]) || isSafeValue(m[4])) {
    return null;
  }
  return cutDecision(m, m[4], "credential_assignment");
}

function decideCutPair(m) {
  var value = m[4] !== undefined ? m[4] : m[6];
  if (endsInSkipWord(m[2]) || isSafeValue(value) || !pairValueIsSecret(m[1], value)) {
    return null;
  }
  return cutDecision(m, value, "credential_pair");
}

function decideValueHead(m, text) {
  if (endsInSkipWord(m[2]) || isSafeValue(m[4])) {
    return null;
  }
  var stop = m.index + m[0].length;
  while (stop < text.length && !ES_SPACE.test(text.charAt(stop))) {
    stop++;
  }
  var whole = ASSIGNMENT_ANCHORED.exec(text.substring(m.index, stop));
  if (whole === null) {
    return null;
  }
  var replaced = ASSIGNMENT_ROW[2].apply(null, whole);
  if (replaced === whole[0]) {
    return null;
  }
  return [replaced, m.index + whole[0].length];
}

function cutValueStart(m, group) {
  return cutValueEnd(m) - group.length;
}

function applyExtraPasses(text) {
  text = extraPass(EMPTY_USER_ADDRESS, text, decideEmptyUserAddress, function (m) {
    return m.index + m[0].length - 1 - m[1].length;
  });
  text = extraPass(CUT_FLAG, text, decideCutFlag, function (m) {
    return cutValueStart(m, m[2]);
  });
  text = extraPass(CUT_ASSIGNMENT, text, decideCutAssignment, function (m) {
    return cutValueStart(m, m[4]);
  });
  text = extraPass(VALUE_HEAD, text, decideValueHead, function (m) {
    return m.index + m[0].length;
  });
  return extraPass(CUT_PAIR, text, decideCutPair, function (m) {
    return cutValueStart(m, m[4] !== undefined ? m[4] : m[6]);
  });
}

function redactSecrets(text) {
  if (text.length < MIN_SCAN_LENGTH) {
    return text;
  }
  for (var i = 0; i < DETECTORS.length; i++) {
    var row = DETECTORS[i];
    if (row[1] === null) {
      text = OWN[row[0]](text);
    } else {
      row[1].lastIndex = 0;
      text = text.replace(row[1], row[2]);
    }
  }
  return applyExtraPasses(text);
}

// The two log templates of the Signal adapter that print signal-cli error text.
var RPC_ERROR = /Signal RPC (?:error \(|\S+ failed:)/;
var UUID_ANYWHERE = /\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b|\b[0-9a-fA-F]{32}\b/g;

function redactRpcUuid(text) {
  var found = RPC_ERROR.exec(text);
  if (found === null) {
    return text;
  }
  var cut = found.index + found[0].length;
  return text.substring(0, cut) + text.substring(cut).replace(UUID_ANYWHERE, "<account>");
}

function process(event) {
  var message = event.Get("message");
  if (typeof message !== "string") {
    return;
  }
  message = redactRpcUuid(message);
  event.Put("message", redactSecrets(message));
}
