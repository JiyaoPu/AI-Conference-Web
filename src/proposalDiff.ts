/**
 * Semantic block + inline token diff engine for Proposal Loop Markdown review.
 *
 * Splits Markdown into semantic blocks (headings, paragraphs, lists, fenced
 * code, display math `$$...$$`, GFM tables) so rendering never breaks KaTeX
 * or tables, pairs similar removed/added blocks into `modified` blocks, and
 * computes CJK/word/inline-math-safe token diffs within modified text blocks.
 */

export type MarkdownBlockKind = "heading" | "math" | "code" | "table" | "list" | "paragraph";

export interface MarkdownBlock {
  kind: MarkdownBlockKind;
  raw: string;
  normalized: string;
}

export interface InlineTokenSpan {
  kind: "equal" | "added" | "removed";
  text: string;
}

export interface DiffBlock {
  id: string;
  status: "unchanged" | "added" | "removed" | "modified";
  kind: MarkdownBlockKind;
  oldText: string;
  newText: string;
  /** Non-null for `modified` prose/heading/list blocks where inline highlighting is safe. */
  inlineSpans: InlineTokenSpan[] | null;
  /** 1-based index among changed blocks (added/removed/modified), or null if unchanged. */
  changeIndex: number | null;
}

export interface ProposalDiffResult {
  blocks: DiffBlock[];
  changedCount: number;
  addedUnits: number;
  removedUnits: number;
}

function normalizeBlock(text: string): string {
  return text.replace(/\r\n/g, "\n").trim().replace(/[ \t]+/g, " ");
}

/** Split Markdown into atomic semantic blocks without slicing math/code/tables. */
export function splitMarkdownBlocks(markdown: string): MarkdownBlock[] {
  const lines = markdown.replace(/\r\n/g, "\n").split("\n");
  const blocks: MarkdownBlock[] = [];
  let i = 0;

  const push = (kind: MarkdownBlockKind, rawLines: string[]) => {
    const raw = rawLines.join("\n").trim();
    if (!raw) return;
    blocks.push({ kind, raw, normalized: normalizeBlock(raw) });
  };

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();
    if (!trimmed) {
      i += 1;
      continue;
    }

    // Fenced code block
    const fenceMatch = trimmed.match(/^(`{3,}|~{3,})/);
    if (fenceMatch) {
      const marker = fenceMatch[1][0];
      const len = fenceMatch[1].length;
      const buf = [line];
      i += 1;
      while (i < lines.length) {
        buf.push(lines[i]);
        const closeTrim = lines[i].trim();
        if (closeTrim.startsWith(marker.repeat(len)) && closeTrim.replaceAll(marker, "") === "") {
          i += 1;
          break;
        }
        i += 1;
      }
      push("code", buf);
      continue;
    }

    // Display math block $$...$$
    if (trimmed.startsWith("$$")) {
      const buf = [line];
      if (trimmed.length > 2 && trimmed.endsWith("$$")) {
        i += 1;
        push("math", buf);
        continue;
      }
      i += 1;
      while (i < lines.length) {
        buf.push(lines[i]);
        if (lines[i].trim().endsWith("$$")) {
          i += 1;
          break;
        }
        i += 1;
      }
      push("math", buf);
      continue;
    }

    // Heading
    if (/^#{1,6}\s+/.test(trimmed)) {
      push("heading", [line]);
      i += 1;
      continue;
    }

    // GFM table (line starts with | or has | and next line is separator)
    if (
      (trimmed.startsWith("|") && trimmed.includes("|")) ||
      (trimmed.includes("|") && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1]))
    ) {
      const buf = [line];
      i += 1;
      while (i < lines.length && lines[i].trim() && lines[i].includes("|")) {
        buf.push(lines[i]);
        i += 1;
      }
      push("table", buf);
      continue;
    }

    // List item block (keep individual list items separate for crisp per-bullet diffing)
    if (/^\s*(?:[-*+]|\d+[.)])\s+/.test(line)) {
      const buf = [line];
      i += 1;
      while (
        i < lines.length &&
        lines[i].trim() !== "" &&
        !/^\s*(?:[-*+]|\d+[.)])\s+/.test(lines[i]) &&
        !/^#{1,6}\s+/.test(lines[i].trim()) &&
        !lines[i].trim().startsWith("```") &&
        !lines[i].trim().startsWith("$$")
      ) {
        buf.push(lines[i]);
        i += 1;
      }
      push("list", buf);
      continue;
    }

    // Standard paragraph
    const buf = [line];
    i += 1;
    while (
      i < lines.length &&
      lines[i].trim() !== "" &&
      !/^#{1,6}\s+/.test(lines[i].trim()) &&
      !/^\s*(?:[-*+]|\d+[.)])\s+/.test(lines[i]) &&
      !lines[i].trim().startsWith("```") &&
      !lines[i].trim().startsWith("$$") &&
      !(lines[i].trim().startsWith("|") && lines[i].includes("|"))
    ) {
      buf.push(lines[i]);
      i += 1;
    }
    push("paragraph", buf);
  }

  return blocks;
}

/** Tokenize text while keeping inline math `$...$`, inline code `` `...` ``, CJK chars, and words intact. */
export function tokenizeInline(text: string): string[] {
  const tokens: string[] = [];
  const regex = /(\$\$[\s\S]*?\$\$|\$[^$\n]+\$|`[^`\n]+`|[\u4e00-\u9fff\u3400-\u4dbf]|[^\s\u4e00-\u9fff\u3400-\u4dbf$`]+|\s+|[$`])/g;
  let match: RegExpExecArray | null;
  while ((match = regex.exec(text)) !== null) {
    tokens.push(match[0]);
  }
  return tokens;
}

function lcsMatrix<T>(a: T[], b: T[], eq: (x: T, y: T) => boolean): number[][] {
  const m = a.length;
  const n = b.length;
  const dp: number[][] = Array.from({ length: m + 1 }, () => new Array<number>(n + 1).fill(0));
  for (let i = m - 1; i >= 0; i -= 1) {
    for (let j = n - 1; j >= 0; j -= 1) {
      if (eq(a[i], b[j])) {
        dp[i][j] = dp[i + 1][j + 1] + 1;
      } else {
        dp[i][j] = Math.max(dp[i + 1][j], dp[i][j + 1]);
      }
    }
  }
  return dp;
}

function wordUnits(text: string): number {
  return tokenizeInline(text).filter((t) => t.trim().length > 0).length;
}

function jaccardSimilarity(a: string, b: string): number {
  const setA = new Set(tokenizeInline(a.toLowerCase()).filter((t) => t.trim().length > 0));
  const setB = new Set(tokenizeInline(b.toLowerCase()).filter((t) => t.trim().length > 0));
  if (setA.size === 0 && setB.size === 0) return 1;
  if (setA.size === 0 || setB.size === 0) return 0;
  let intersect = 0;
  for (const tok of setA) {
    if (setB.has(tok)) intersect += 1;
  }
  return intersect / (setA.size + setB.size - intersect);
}

/** Word/CJK-level inline diff with span coalescing; caps cost on huge paragraphs. */
export function diffInlineTokens(oldText: string, newText: string): InlineTokenSpan[] {
  const oldTokens = tokenizeInline(oldText);
  const newTokens = tokenizeInline(newText);

  // Guard against quadratic blowup on abnormally large single blocks
  if (oldTokens.length * newTokens.length > 180_000) {
    return [
      { kind: "removed", text: oldText },
      { kind: "added", text: newText },
    ];
  }

  const dp = lcsMatrix(oldTokens, newTokens, (x, y) => x === y);
  const raw: InlineTokenSpan[] = [];
  let i = 0;
  let j = 0;
  while (i < oldTokens.length && j < newTokens.length) {
    if (oldTokens[i] === newTokens[j]) {
      raw.push({ kind: "equal", text: oldTokens[i] });
      i += 1;
      j += 1;
    } else if (dp[i + 1][j] >= dp[i][j + 1]) {
      raw.push({ kind: "removed", text: oldTokens[i] });
      i += 1;
    } else {
      raw.push({ kind: "added", text: newTokens[j] });
      j += 1;
    }
  }
  while (i < oldTokens.length) {
    raw.push({ kind: "removed", text: oldTokens[i] });
    i += 1;
  }
  while (j < newTokens.length) {
    raw.push({ kind: "added", text: newTokens[j] });
    j += 1;
  }

  // Coalesce adjacent spans of the same kind
  const merged: InlineTokenSpan[] = [];
  for (const span of raw) {
    const prev = merged[merged.length - 1];
    if (prev && prev.kind === span.kind) {
      prev.text += span.text;
    } else {
      merged.push({ ...span });
    }
  }
  return merged;
}

function isInlineSafeKind(kind: MarkdownBlockKind): boolean {
  return kind === "paragraph" || kind === "list" || kind === "heading";
}

/** Compute structured block + inline diff between two Markdown proposal versions. */
export function diffProposalMarkdown(oldMarkdown: string, newMarkdown: string): ProposalDiffResult {
  const oldBlocks = splitMarkdownBlocks(oldMarkdown);
  const newBlocks = splitMarkdownBlocks(newMarkdown);

  const dp = lcsMatrix(oldBlocks, newBlocks, (a, b) => a.kind === b.kind && a.normalized === b.normalized);
  type RawOp = { op: "equal"; oldBlock: MarkdownBlock; newBlock: MarkdownBlock }
    | { op: "removed"; oldBlock: MarkdownBlock }
    | { op: "added"; newBlock: MarkdownBlock };

  const ops: RawOp[] = [];
  let i = 0;
  let j = 0;
  while (i < oldBlocks.length && j < newBlocks.length) {
    if (oldBlocks[i].kind === newBlocks[j].kind && oldBlocks[i].normalized === newBlocks[j].normalized) {
      ops.push({ op: "equal", oldBlock: oldBlocks[i], newBlock: newBlocks[j] });
      i += 1;
      j += 1;
    } else if (dp[i + 1][j] >= dp[i][j + 1]) {
      ops.push({ op: "removed", oldBlock: oldBlocks[i] });
      i += 1;
    } else {
      ops.push({ op: "added", newBlock: newBlocks[j] });
      j += 1;
    }
  }
  while (i < oldBlocks.length) {
    ops.push({ op: "removed", oldBlock: oldBlocks[i] });
    i += 1;
  }
  while (j < newBlocks.length) {
    ops.push({ op: "added", newBlock: newBlocks[j] });
    j += 1;
  }

  // Pair contiguous removed+added runs with best similarity into `modified` blocks
  const resultBlocks: DiffBlock[] = [];
  let idx = 0;
  let changeCounter = 0;
  let addedUnits = 0;
  let removedUnits = 0;

  const pushBlock = (block: Omit<DiffBlock, "id" | "changeIndex">) => {
    const isChanged = block.status !== "unchanged";
    if (isChanged) changeCounter += 1;
    resultBlocks.push({
      ...block,
      id: `pdiff-${resultBlocks.length}`,
      changeIndex: isChanged ? changeCounter : null,
    });
  };

  while (idx < ops.length) {
    const current = ops[idx];
    if (current.op === "equal") {
      pushBlock({
        status: "unchanged",
        kind: current.newBlock.kind,
        oldText: current.oldBlock.raw,
        newText: current.newBlock.raw,
        inlineSpans: null,
      });
      idx += 1;
      continue;
    }

    // Gather contiguous hunk of removed & added blocks
    const removedRun: MarkdownBlock[] = [];
    const addedRun: MarkdownBlock[] = [];
    while (idx < ops.length && ops[idx].op !== "equal") {
      const item = ops[idx];
      if (item.op === "removed") removedRun.push(item.oldBlock);
      else if (item.op === "added") addedRun.push(item.newBlock);
      idx += 1;
    }

    // Greedy monotone pairing for modified blocks when similarity >= 0.22
    const pairedAdded = new Set<number>();
    const pairedRemoved = new Map<number, number>();
    let lastAddedMatched = -1;
    for (let r = 0; r < removedRun.length; r += 1) {
      let bestA = -1;
      let bestSim = 0.22;
      for (let a = lastAddedMatched + 1; a < addedRun.length; a += 1) {
        if (pairedAdded.has(a)) continue;
        if (removedRun[r].kind !== addedRun[a].kind && !(isInlineSafeKind(removedRun[r].kind) && isInlineSafeKind(addedRun[a].kind))) {
          continue;
        }
        const sim = jaccardSimilarity(removedRun[r].normalized, addedRun[a].normalized);
        if (sim >= bestSim) {
          bestSim = sim;
          bestA = a;
        }
      }
      if (bestA >= 0) {
        pairedRemoved.set(r, bestA);
        pairedAdded.add(bestA);
        lastAddedMatched = bestA;
      }
    }

    let nextAddedToEmit = 0;
    for (let r = 0; r < removedRun.length; r += 1) {
      const matchA = pairedRemoved.get(r);
      if (matchA === undefined) {
        removedUnits += wordUnits(removedRun[r].raw);
        pushBlock({
          status: "removed",
          kind: removedRun[r].kind,
          oldText: removedRun[r].raw,
          newText: "",
          inlineSpans: null,
        });
      } else {
        while (nextAddedToEmit < matchA) {
          if (!pairedAdded.has(nextAddedToEmit)) {
            addedUnits += wordUnits(addedRun[nextAddedToEmit].raw);
            pushBlock({
              status: "added",
              kind: addedRun[nextAddedToEmit].kind,
              oldText: "",
              newText: addedRun[nextAddedToEmit].raw,
              inlineSpans: null,
            });
          }
          nextAddedToEmit += 1;
        }
        const oldB = removedRun[r];
        const newB = addedRun[matchA];
        const spans = isInlineSafeKind(newB.kind) ? diffInlineTokens(oldB.raw, newB.raw) : null;
        if (spans) {
          for (const s of spans) {
            if (s.kind === "added") addedUnits += wordUnits(s.text);
            else if (s.kind === "removed") removedUnits += wordUnits(s.text);
          }
        } else {
          removedUnits += wordUnits(oldB.raw);
          addedUnits += wordUnits(newB.raw);
        }
        pushBlock({
          status: "modified",
          kind: newB.kind,
          oldText: oldB.raw,
          newText: newB.raw,
          inlineSpans: spans,
        });
        nextAddedToEmit = matchA + 1;
      }
    }
    while (nextAddedToEmit < addedRun.length) {
      if (!pairedAdded.has(nextAddedToEmit)) {
        addedUnits += wordUnits(addedRun[nextAddedToEmit].raw);
        pushBlock({
          status: "added",
          kind: addedRun[nextAddedToEmit].kind,
          oldText: "",
          newText: addedRun[nextAddedToEmit].raw,
          inlineSpans: null,
        });
      }
      nextAddedToEmit += 1;
    }
  }

  return {
    blocks: resultBlocks,
    changedCount: changeCounter,
    addedUnits,
    removedUnits,
  };
}
