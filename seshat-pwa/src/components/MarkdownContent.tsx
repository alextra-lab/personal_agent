'use client';

import { useMemo, useState, type ComponentProps } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import remarkMath from 'remark-math';
import rehypeKatex from 'rehype-katex';
import type { Components } from 'react-markdown';
import { SESHAT_API } from '@/lib/agui-client';
import { rehypeFactMarks, type MarkSpec } from '@/lib/fact-marks';
import { ArtifactCard } from './ArtifactCard';
import { CodeHighlight } from './CodeHighlight';
import { MermaidBlock } from './MermaidBlock';

// ---------------------------------------------------------------------------
// Artifact URL detection (FRE-368, ADR-0070 Tier 3)
// ---------------------------------------------------------------------------

// Real value comes from the NEXT_PUBLIC_ARTIFACTS_HOST build arg (FRE-895) —
// see Dockerfile.pwa / docker-compose.cloud.yml. The fallback here is an inert
// placeholder, never the real deployment host.
const ARTIFACTS_HOST =
  process.env.NEXT_PUBLIC_ARTIFACTS_HOST ?? 'artifacts.example.com';

// Matches /xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx (UUID v4 canonical form)
const ARTIFACT_UUID_RE =
  /^\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\/?$/i;

/**
 * Parse an artifact UUID from an href, or return null if it's not an
 * artifacts URL. Catches malformed URLs without throwing.
 */
function tryParseArtifactId(href: string | undefined): string | null {
  if (!href) return null;
  try {
    const u = new URL(href);
    if (u.host !== ARTIFACTS_HOST) return null;
    const m = u.pathname.match(ARTIFACT_UUID_RE);
    return m ? m[1] : null;
  } catch {
    return null;
  }
}

// The gateway download route of a zip artifact (FRE-1872). A zip has no public URL, so the model
// names this route instead. It is a path on the gateway: relative, or on the gateway's own host.
const DOWNLOAD_PATH_RE =
  /^\/api\/v1\/artifacts\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\/download\/?$/i;

/** Parse an artifact UUID from a gateway download href, or return null. Never throws. */
function tryParseDownloadId(href: string | undefined): string | null {
  if (!href) return null;
  try {
    const gateway = new URL(SESHAT_API);
    const u = new URL(href, gateway);
    if (u.host !== gateway.host) return null;
    const m = u.pathname.match(DOWNLOAD_PATH_RE);
    return m ? m[1] : null;
  } catch {
    return null;
  }
}

interface MarkdownContentProps {
  content: string;
  /**
   * `note` reads a little quieter than the answer (FRE-1953): the same serif prose, a size
   * smaller, in the soft ink. Default `answer`.
   */
  tone?: 'answer' | 'note';
  /**
   * Marks of the facts check (FRE-2011). Each one is placed in the rendered text only when its quote
   * occurs exactly once outside links, code, formulas and footnotes (see `lib/fact-marks.ts`).
   */
  marks?: readonly MarkSpec[];
}

function CopyIcon() {
  return (
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16" fill="currentColor" className="w-3.5 h-3.5">
      <path d="M5.5 3.5A1.5 1.5 0 0 1 7 2h2.879a1.5 1.5 0 0 1 1.06.44l2.122 2.12a1.5 1.5 0 0 1 .439 1.061V9.5A1.5 1.5 0 0 1 12 11H9.5a.5.5 0 0 1 0-1H12a.5.5 0 0 0 .5-.5V6H10a1 1 0 0 1-1-1V2.5H7a.5.5 0 0 0-.5.5v1a.5.5 0 0 1-1 0V3.5Z" />
      <path d="M4.5 6a1.5 1.5 0 0 0-1.5 1.5v5A1.5 1.5 0 0 0 4.5 14h3A1.5 1.5 0 0 0 9 12.5v-5A1.5 1.5 0 0 0 7.5 6h-3Zm0 1h3a.5.5 0 0 1 .5.5v5a.5.5 0 0 1-.5.5h-3a.5.5 0 0 1-.5-.5v-5a.5.5 0 0 1 .5-.5Z" />
    </svg>
  );
}

function CheckIcon() {
  return (
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16" fill="currentColor" className="w-3.5 h-3.5">
      <path fillRule="evenodd" d="M12.416 3.376a.75.75 0 0 1 .208 1.04l-5 7.5a.75.75 0 0 1-1.154.114l-3-3a.75.75 0 0 1 1.06-1.06l2.353 2.353 4.431-6.647a.75.75 0 0 1 1.102-.3Z" clipRule="evenodd" />
    </svg>
  );
}

/** Code block with language label and copy button, styled like Claude.ai. */
function CodeBlock({ language, children }: { language: string; children: string }) {
  const [copied, setCopied] = useState(false);

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(children);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      // clipboard API unavailable — silent fail
    }
  };

  return (
    // palette-allowlist:start — code blocks stay a fixed dark island in both
    // app themes (FRE-1264): the syntax-highlight theme (highlight.js
    // github-dark, imported in layout.tsx) assumes a dark background, and
    // swapping it per-theme is real work ungated by any AC here — a
    // documented follow-up, not silently left scattered.
    <div className="relative group/code rounded-lg overflow-hidden my-2 border border-slate-700/50">
      {/* Code block header bar */}
      <div className="flex items-center justify-between px-3 py-1.5 bg-slate-800 border-b border-slate-700/50">
        <span className="text-xs text-slate-500 font-mono">{language}</span>
        <button
          onClick={handleCopy}
          className={`flex items-center gap-1 text-xs px-2 py-0.5 rounded transition-colors ${
            copied
              ? 'text-emerald-400'
              : 'text-slate-500 hover:text-slate-300'
          }`}
          aria-label="Copy code"
        >
          {copied ? (
            <>
              <CheckIcon />
              <span>Copied</span>
            </>
          ) : (
            <>
              <CopyIcon />
              <span>Copy</span>
            </>
          )}
        </button>
      </div>
      <pre className="m-0 p-3 overflow-x-auto text-xs leading-relaxed bg-[#0d1117]">
        <CodeHighlight language={language} code={children} />
      </pre>
    </div>
    // palette-allowlist:end
  );
}

const markdownComponents: Components = {
  code({ className, children }) {
    const isInline = !className;
    const languageMatch = className?.match(/language-(\w+)/);
    const language = languageMatch ? languageMatch[1] : 'text';

    if (!isInline && language === 'mermaid') {
      return <MermaidBlock chart={String(children).replace(/\n$/, '')} />;
    }

    if (isInline) {
      return (
        <code className="text-xs font-mono px-1 py-0.5 rounded bg-line/60 text-ink">
          {children}
        </code>
      );
    }

    return (
      <CodeBlock language={language}>
        {String(children).replace(/\n$/, '')}
      </CodeBlock>
    );
  },
  // FRE-1651: a wide table scrolls inside its own box, so it cannot widen the
  // message column.
  table({ children }) {
    return (
      <div className="overflow-x-auto">
        <table>{children}</table>
      </div>
    );
  },
  // FRE-1651: same for display math, which KaTeX sets on one unwrappable line.
  // Every prop passes through: KaTeX lays out its output with inline styles
  // and hides the visual copy from screen readers with aria-hidden.
  span({ node: _node, ...props }) {
    if (props.className?.split(' ').includes('katex-display')) {
      return (
        <div className="overflow-x-auto overflow-y-hidden">
          <span {...props} />
        </div>
      );
    }
    return <span {...props} />;
  },
  a({ href, children }) {
    // Tier 3 (ADR-0070): intercept artifact URLs and render an inline card.
    const downloadId = tryParseDownloadId(href);
    if (downloadId) {
      return <ArtifactCard artifactId={downloadId} fallbackHref={href ?? ''} downloadOnly />;
    }
    const artifactId = tryParseArtifactId(href);
    if (artifactId) {
      return (
        <ArtifactCard
          artifactId={artifactId}
          fallbackHref={href ?? ''}
        />
      );
    }
    return (
      <a
        href={href}
        target="_blank"
        rel="noopener noreferrer"
        className="text-accent underline underline-offset-2 hover:text-accent-hover"
      >
        {children}
      </a>
    );
  },
};

type RehypePlugins = NonNullable<ComponentProps<typeof ReactMarkdown>['rehypePlugins']>;

/**
 * Renders markdown content from the assistant.
 *
 * Uses react-markdown + remark-gfm with syntax highlighting.
 * Code blocks include a language label and copy button.
 */
export function MarkdownContent({ content, tone = 'answer', marks }: MarkdownContentProps) {
  const rehypePlugins = useMemo<RehypePlugins>(
    () =>
      marks && marks.length > 0
        ? [rehypeKatex, [rehypeFactMarks, { marks }] as unknown as RehypePlugins[number]]
        : [rehypeKatex],
    [marks],
  );
  return (
    <div
      data-tone={tone}
      className={[
        // A note (FRE-1953): 15px in the soft ink, still readable text and not a caption.
        tone === 'note'
          ? 'prose-p:text-[15px] prose-li:text-[15px] prose-p:text-ink/75 prose-li:text-ink/75 prose-strong:text-ink/75'
          : '',
        // Serif prose (FRE-1264 AC-4): 17px/1.6 on paragraphs and list items,
        // targeted the same way spacing already is below rather than a bare
        // container text-size override (which a plugin-scale utility like
        // prose-sm could otherwise out-cascade).
        'prose dark:prose-invert font-serif max-w-none',
        'prose-p:text-[17px] prose-p:leading-[1.6] prose-li:text-[17px] prose-li:leading-[1.6]',
        'prose-p:my-1.5 prose-headings:mt-3 prose-headings:mb-1.5',
        'prose-ul:my-1.5 prose-ol:my-1.5 prose-li:my-0.5',
        'prose-pre:my-0 prose-pre:p-0 prose-pre:bg-transparent prose-pre:rounded-none',
        'prose-code:before:content-none prose-code:after:content-none',
        'prose-table:text-xs',
        'break-words',
      ].join(' ')}
    >
      <ReactMarkdown
        // FRE-1651: single dollar signs are money ("$554–816"), not math. Inline
        // math needs double dollar signs; display math is unchanged.
        remarkPlugins={[remarkGfm, [remarkMath, { singleDollarTextMath: false }]]}
        rehypePlugins={rehypePlugins}
        components={markdownComponents}
      >
        {content}
      </ReactMarkdown>
    </div>
  );
}
