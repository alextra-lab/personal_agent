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
function groupDetector(name, index, accept) {
  return function () {
    var a = arguments;
    var whole = a[0];
    var secret = a[index];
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
  var value = a[3] !== undefined ? a[3] : a[5];
  if (value === undefined || isSafeValue(value) || !pairValueIsSecret(a[1], value)) {
    return whole;
  }
  // The value starts after the key word, the optional quote or bracket, the separator and the quote.
  var at = whole.indexOf(value, a[1].length);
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
var KEY_TAIL = new RegExp(
  "^(?:\\s|\\\\[nr]|(?:Proc-Type|DEK-Info):[^\\r\\n\\\\]{0,200})*" +
  "[A-Za-z0-9+/]{24,}={0,2}" +
  "(?:(?:\\s|\\\\[nr])+[A-Za-z0-9+/]{16,}={0,2})*" +
  "(?:(?:\\s|\\\\[nr])+[A-Za-z0-9+/]{0,62}={1,2}(?=\\s|\\\\[nr]|$))?"
);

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
  var endAt = -2;      // index of the cached END marker; -1: none after `endFrom`; -2: nothing cached
  var endLength = 0;
  var endFrom = 0;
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
      endFrom = bodyStart;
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
      var tail = KEY_TAIL.exec(text.substring(bodyStart, bodyStart + KEY_BODY_MAX + 4096));
      if (tail !== null) {
        out += text.substring(copied, start) + marker("private_key");
        copied = bodyStart + tail[0].length;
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

// The ordered detector table. The first element of each row is the detector name. The parity test
// reads the names from here, so keep one name per row at the start of the row. `null` in the
// second position means that the detector has its own function (listed in `OWN`).
var DETECTORS = [
  ["private_key", null, null],
  ["aws_access_key", /\b(?:AKIA|ASIA)[0-9A-Z]{16}\b/g, replaceAll("aws_access_key")],
  ["jwt", null, null],
  ["github_pat", /\bgh[pousr]_[A-Za-z0-9]{20,}\b/g, replaceAll("github_pat")],
  ["slack_token", /\bxox[abposr]-[A-Za-z0-9-]{10,}\b/g, replaceAll("slack_token")],
  ["api_key", /\b(?:sk|pk|rk)-[A-Za-z0-9_-]{16,}\b/g, replaceAll("api_key")],
  ["connection_string", /\b[a-zA-Z][a-zA-Z0-9+.-]{0,31}:\/\/[^\s:\/@]+:([^\s@\/]+)@/g,
    groupDetector("connection_string", 1)],
  ["credential_flag",
    /--[a-z-]{0,40}(?:password|passwd|secret|api-?key|token|access-?key)[=\s]+(['"]?)([^\s'"]{4,})\1/gi,
    groupDetector("credential_flag", 2)],
  ["credential_assignment",
    /(?:password|passwd|pwd|secret|api[_-]?key|apikey|token|access[_-]?key)\s*[:=]\s*(['"]?)([^\s'",;)}\]]{4,})\1/gi,
    groupDetector("credential_assignment", 2)],
  ["bearer_token", /\bbearer\s+(?=[^\s'",;)}\[\]]*\d)([^\s'",;)}\[\]]{16,})/gi,
    groupDetector("bearer_token", 1)],
  ["basic_auth", /\bbasic\s+([A-Za-z0-9+\/]{16,})(={0,2})/gi, basicAuth],
  ["credential_pair",
    /(password|passwd|pwd|secret_?key|secret|api[_-]?key|apikey|access[_-]?key|token)(?:(?:['"]\]?)?\s*[:=]\s*(['"])((?:\\.|(?!\2)[^\\\n]){4,})\2|\\['"]\]?\s*[:=]\s*\\(['"])((?:(?!\\\4)[^\n]){4,})\\\4)/gi,
    credentialPair],
  ["email", /[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b/g, replaceAll("email")]
];

var OWN = {private_key: redactPrivateKey, jwt: redactJwt};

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
  return text;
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
