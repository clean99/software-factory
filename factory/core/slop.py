"""Diff and prose hygiene checks.

Each rule encodes a concrete reason maintainers reject or distrust a PR. Hard rules fail the
gate; soft rules warn and fail only when they pile up.
"""
import io
import pathlib
import re
import tokenize

from factory.core import privacy, published
from factory.core.privacy import SECRET_PATTERNS, identity_markers
from factory.util import CONFIG, CommandError, gh_json, git, read_json, run

# Scheme libraries keep their suite as a sibling library named exactly test.sld (chibi-scheme: lib/srfi/41/test.sld).
# A whole test/tests directory segment counts in any ASCII case (PolyML: Tests/Succeed/Test224.ML); re.I is not used,
# since it would fold non-ASCII letters too and widen every other alternative.
_TEST_PATH = re.compile(
    r"(^|/)(__tests__|__mocks__|[Tt][Ee][Ss][Tt][Ss]?|spec|e2e|fixtures?|integration[-_]tests?)/|\.(test|spec|stories)\.[a-z]+$|_test\.(go|py)$|(^|/)test_[^/]*\.py$"
    r"|(^|/)test\.sld\Z"
)
# chibi's lib/chibi/test.sld is the (chibi test) framework that every suite imports, wherever a copy of it sits (also
# under tests/ or fixtures/): a change there is source that red-to-green must revert, never the regression test.
TEST_FRAMEWORK = re.compile(r"(^|/)lib/chibi/test\.sld\Z")


class _TestPath:
    """TEST_PATH.search(path): a test file, except that a test framework never counts as one."""

    def search(self, path):
        return None if TEST_FRAMEWORK.search(path) else _TEST_PATH.search(path)


TEST_PATH = _TestPath()
DOC_PATH = re.compile(r"\.(md|mdx|rst|txt)$|(^|/)(docs?|\.changeset)/")
SNAPSHOT_PATH = re.compile(r"__snapshots__/|\.snap$")
GENERATED_PATH = re.compile(r"(^|/)(generated|__generated__)/|\.generated\.[a-z]+$|\.gen\.[a-z]+$")


def is_generated(path, meta):
    import fnmatch

    return bool(GENERATED_PATH.search(path)) or any(fnmatch.fnmatch(path, g) for g in meta.get("generated_paths", []))
LOCKFILES = re.compile(
    r"(^|/)(package-lock\.json|pnpm-lock\.yaml|yarn\.lock|bun\.lockb?|poetry\.lock|Cargo\.lock|uv\.lock|Gemfile\.lock|go\.sum)$"
)
JUNK_PATH = re.compile(r"(^|/)(\.DS_Store|\.idea|\.vscode|\.env(?:\.[^/]*)?|coverage|dist|build|\.turbo|__pycache__|node_modules)(/|$)|\.(pem|key|pyc)$")
CONVENTIONAL_DIRS = {"node_modules", "dist", "build", "coverage", ".idea", ".vscode"}

SLASH_COMMENT_EXT = re.compile(r"\.(m?[jt]sx?|cjs|vue|svelte|go|rs|java|kt|swift|c|cc|cpp|h|hpp|cs|scss|less|css|dart|php)$")
HASH_COMMENT_EXT = re.compile(r"\.(py|sh|bash|zsh|ya?ml|toml|rb|r|pl|dockerfile)$|(^|/)Dockerfile$|(^|/)Makefile$")
HTML_COMMENT_EXT = re.compile(r"\.(vue|svelte|html?|xml)$")

DIRECTIVE = re.compile(r"(eslint-disable|@ts-(expect-error|ignore|nocheck)|prettier-ignore|biome-ignore|noqa|type:\s*ignore|istanbul ignore|c8 ignore|pragma)")

CODE_ATTRIBUTION = [
    (re.compile(r"generated (with|by|using) .{0,20}(claude|chatgpt|gpt|copilot|cursor|codex|gemini|\bai\b)", re.I), "generator footer"),
]

MODEL_ROUTE = re.compile(r"\bclaude-(?:deepseek|gpt)-[\w.-]+|\b[a-z][\w.-]*-\d[\w.-]*-ap(?:-(?:low|medium|high|xhigh|max))?\b", re.I)

HARD_AI_TELLS = [
    (re.compile(r"co-authored-by:.*(claude|anthropic|openai|copilot|gpt|cursor|codex|gemini|noreply@anthropic)", re.I), "AI co-author trailer"),
    (re.compile(r"NEEDS USER DECISION|TODO\(user\)|<placeholder>|\[insert", re.I), "unresolved placeholder"),
    (MODEL_ROUTE, "internal name of a model; write the name its maker uses, such as DeepSeek V4.1 Flash"),
]

SOFT_TELLS = [
    r"\bcomprehensive(ly)?\b", r"\brobust(ly|ness)?\b", r"\bseamless(ly)?\b", r"\bleverag(e|es|ed|ing)\b",
    r"\butiliz(e|es|ed|ing)\b", r"\bdelv(e|es|ing)\b", r"\bstreamlin(e|es|ed|ing)\b", r"\bcutting-edge\b",
    r"\belevat(e|es|ing)\b", r"\bempower(s|ing)?\b", r"\bmeticulous(ly)?\b", r"\bintricate\b", r"\bpivotal\b",
    r"\bcrucial\b", r"\bfurthermore\b", r"\bmoreover\b", r"\badditionally\b", r"\bin conclusion\b",
    r"\bthis (pr|pull request) (aims|introduces|adds)\b", r"\bgame[- ]changer\b", r"\bbest practices?\b",
    r"\benhanc(e|es|ed|ing|ement)\b", r"\bensur(e|es|ing)\b", r"\bkey (changes|improvements)\b",
    r"\bnow (properly|correctly)\b", r"\bgracefully\b", r"\bsignificantly\b",
    r"\b(claude|chatgpt)\b",
]
SOFT_TELLS = [re.compile(p, re.I) for p in SOFT_TELLS]
EMOJI = re.compile("[\U0001F300-\U0001FAFF☀-➿]")


def comment_text(path, line):
    s = line.strip()
    if not s or s == "*/" or s.startswith("#!"):
        return ""
    if HASH_COMMENT_EXT.search(path):
        try:
            return next((token.string for token in tokenize.generate_tokens(io.StringIO(line).readline) if token.type == tokenize.COMMENT), "")
        except (tokenize.TokenError, IndentationError, SyntaxError):
            return ""
    if SLASH_COMMENT_EXT.search(path):
        if s == "*" or s.startswith("* "):
            return s
        comments, at = [], 0
        javascript = bool(re.search(r"\.(m?[jt]sx?|cjs|vue|svelte)$", path))
        while at < len(line):
            if line.startswith("//", at):
                comments.append(line[at:])
                break
            if line.startswith("/*", at):
                end = line.find("*/", at + 2)
                end = len(line) if end < 0 else end + 2
                comments.append(line[at:end])
                at = end
            elif line[at] in "\"'`":
                quote = line[at]
                at += 1
                while at < len(line) and line[at] != quote:
                    at += 2 if line[at] == "\\" else 1
                at += 1
            elif javascript and line[at] == "/" and re.search(r"(?:^|[=([{,:;!?&|]|\b(?:return|throw|case|yield))\s*$", line[:at]):
                at += 1
                in_class = False
                while at < len(line):
                    char = line[at]
                    at += 1
                    if char == "\\":
                        at += 1
                    elif char == "[":
                        in_class = True
                    elif char == "]":
                        in_class = False
                    elif char == "/" and not in_class:
                        break
            else:
                at += 1
        if comments:
            return " ".join(comments)
    if HTML_COMMENT_EXT.search(path):
        return " ".join(re.findall(r"<!--.*?(?:-->|$)", line))
    return ""


def is_comment(path, line):
    return bool(comment_text(path, line))


HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def parse_diff(text):
    """Per file: added lines (text and new line number) and removed lines (old line number)."""
    files, current, old_path, old_no, new_no, hunk = {}, None, None, 0, 0, 0
    for line in text.splitlines():
        if line.startswith("diff --git "):
            current = old_path = None
        elif line.startswith("+++ "):
            name = line[4:]
            current = old_path if name == "/dev/null" else name[2:] if name.startswith("b/") else name
            if current:
                files.setdefault(current, {"deleted": name == "/dev/null", "added": [], "removed": 0, "added_at": [], "removed_at": [], "added_hunk": [], "removed_text": [], "removed_hunk": []})
        elif line.startswith("--- "):
            name = line[4:]
            old_path = name[2:] if name.startswith("a/") else name
        elif line.startswith("@@"):
            m = HUNK.match(line)
            if m:
                old_no, new_no = int(m.group(1)), int(m.group(2))
                hunk = hunk + 1 if current else 0
        elif current and line.startswith("+"):
            files[current]["added"].append(line[1:])
            files[current]["added_at"].append(new_no)
            files[current]["added_hunk"].append(hunk)
            new_no += 1
        elif current and line.startswith("-"):
            files[current]["removed"] += 1
            files[current]["removed_at"].append(old_no)
            files[current]["removed_text"].append(line[1:])
            files[current]["removed_hunk"].append(hunk)
            old_no += 1
    return files


def rust_test_module_start(clone, ref, path):
    """First line of the trailing test section in a Rust file at ref: a #[cfg(test)] module or, as in Oxc rules, a bare #[test] fn."""
    if not path.endswith(".rs"):
        return None
    proc = run(["git", "-C", str(clone), "show", f"{ref}:{path}"], check=False)
    if proc.returncode != 0:
        return None
    for number, line in enumerate(proc.stdout.splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith("#[cfg(test)]") or stripped.startswith("#[test]"):
            return number
    return None


ASSERTION = re.compile(r"\b(expect|assert\w*|should|t\.(is|deepEqual|true|false|throws)|(?:not)?(?:[Dd]eep)?[Ss]trictEqual|toMatch\w*|toEqual|toBe\w*|toHave\w*|toThrow\w*|toContain\w*)\b|(?<![\w.])(?:not\.)?(?:is|equal|throws)\s*\(")
WEAK_ASSERTION = re.compile(r"\.(toBeDefined|toBeTruthy|toBeInTheDocument|not\.toBeNull|not\.toBeUndefined)\(\)|\bassert\s+\w+\s*$|assert\.ok\(")
TEST_BLOCK = re.compile(r"\b(it|test)(\.each\([^)]*\))?\(|\bdef test_\w+")
RUST_TEST = re.compile(r"#\[\s*test\s*\]")
GO_TEST = re.compile(r"\bfunc Test\w*\s*\(")


def go_assertions(text):
    aliases = {"require", "assert"}
    for match in re.finditer(r'(?:\b(\w+)\s+)?"github\.com/stretchr/testify/(require|assert)"', text):
        aliases.add(match.group(1) or match.group(2))
    names = "|".join(re.escape(name) for name in sorted(aliases))
    for match in re.finditer(rf"\b(\w+)\s*:=\s*(?:{names})\.New\s*\(", text):
        aliases.add(match.group(1))
    names = "|".join(re.escape(name) for name in sorted(aliases))
    methods = (
        "Equal|EqualValues|Exactly|NotEqual|NoError|Error|ErrorIs|ErrorAs|EqualError|"
        "Contains|NotContains|Len|Empty|NotEmpty|Greater|GreaterOrEqual|Less|LessOrEqual|"
        "True|False|Nil|NotNil|Panics|PanicsWithValue|PanicsWithError|NotPanics|"
        "WithinDuration|InDelta|InEpsilon|Eventually|Never|ElementsMatch|Subset|JSONEq|Regexp|"
        "Zero|NotZero|Same|NotSame|IsType|Implements|NotSubset|NotRegexp|Negative|Positive"
    )
    return re.compile(ASSERTION.pattern + rf"|\bt\.(?:Fatal|Error)f?\s*\(|\b(?:{names})\.(?:{methods})f?\s*\(")


RUST_NON_CODE = re.compile(r'//[^\n]*|/\*|(?:br|cr|r)(#*)"|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])\'', re.S)
RUST_FUNCTION = re.compile(r"\bfn\s+([A-Za-z_]\w*)\s*(?:<[^{};]*>)?\s*\([^{};]*\)[^{};]*\{")
RUST_CALL = re.compile(r"(?<![\w.:])([A-Za-z_]\w*)\s*\(")
RUST_ASSERTION = re.compile(r"\b(?:assert\w*|panic)\s*!\s*[(\[{]")


def rust_code(text):
    """Mask literals and nested comments, preserving newlines and brace positions."""
    at, parts = 0, []
    while match := RUST_NON_CODE.search(text, at):
        start, end = match.span()
        if match[0] == "/*":
            depth = 1
            while depth and end < len(text):
                token = re.search(r"/\*|\*/", text[end:])
                if not token:
                    end = len(text)
                    break
                depth += 1 if token[0] == "/*" else -1
                end += token.end()
        elif match.group(1) is not None:
            closing = '"' + match.group(1)
            close = text.find(closing, end)
            end = len(text) if close < 0 else close + len(closing)
        parts.extend((text[at:start], re.sub(r"[^\n]", " ", text[start:end])))
        at = end
    return "".join(parts) + text[at:]


def rust_functions(code):
    """Read free-function bodies only; nested modules, methods and declarations are not helpers."""
    at = depth = 0
    for token in re.finditer(RUST_FUNCTION.pattern + r"|[{}]", code):
        if token.start() < at:
            continue
        if token.group(1) and depth == 0:
            end, braces = token.end(), 1
            for brace in re.finditer(r"[{}]", code[end:]):
                braces += 1 if brace[0] == "{" else -1
                if braces == 0:
                    at = end + brace.end()
                    yield token.group(1), code[end:at - 1]
                    break
        elif token[0] == "}":
            depth -= 1
        else:
            depth += 1


def rust_asserting_helpers(sources):
    bodies, duplicates = {}, set()
    for source in sources:
        for name, body in rust_functions(rust_code(source)):
            if name in bodies:
                duplicates.add(name)
            bodies[name] = body
    # Do not credit uncalled nested definitions or ambiguous names.
    bodies = {name: body for name, body in bodies.items()
              if name not in duplicates and not re.search(r"\bfn\b|\bmacro_rules\s*!", body)}
    asserting = {name for name, body in bodies.items() if RUST_ASSERTION.search(body)}
    calls = {name: set(RUST_CALL.findall(body)) for name, body in bodies.items()}
    while expanded := {name for name, called in calls.items() if called & asserting} - asserting:
        asserting |= expanded
    return asserting


def rust_helper_sources(clone, ref, path, cache):
    """Use only the scanned ref's file and ancestor test modules, never sibling crates or dirty files."""
    def read(candidate):
        name = str(candidate)
        if name not in cache:
            proc = run(["git", "-C", str(clone), "show", f"{ref}:{name}"], check=False)
            cache[name] = proc.stdout if proc.returncode == 0 else ""
        return cache[name]

    file = pathlib.PurePosixPath(path)
    sources = [read(file)]
    for parent in file.parents:
        if read(parent / "Cargo.toml"):
            break
        module = parent / "mod.rs"
        if module != file:
            sources.append(read(module))
        if parent.name.lower() in {"test", "tests"}:
            break
    return sources


def weak_tests(files, *, clone=None, ref="HEAD"):
    """New tests that cannot fail for the right reason: no assertion, or only existence checks."""
    out, rust_sources = [], {}
    for path, d in files.items():
        if not TEST_PATH.search(path) or SNAPSHOT_PATH.search(path):
            continue
        added = source = "\n".join(d["added"])
        is_rust, is_go = path.endswith(".rs"), path.endswith(".go")
        if is_rust:
            added = rust_code(added)
        pattern = RUST_TEST if is_rust else GO_TEST if is_go else TEST_BLOCK
        matches = list(pattern.finditer(added))
        if not matches:
            continue
        assertion = go_assertions(added) if is_go else ASSERTION
        if is_rust:
            sources = rust_helper_sources(clone, ref, path, rust_sources) if clone else [source]
            helpers = rust_asserting_helpers(sources)
            pattern = ASSERTION.pattern + "|" + RUST_ASSERTION.pattern
            if helpers:
                names = "|".join(re.escape(name) for name in sorted(helpers))
                pattern += rf"|(?<![\w.:])(?:{names})\s*\("
            assertion = re.compile(pattern)
        blocks = [added]
        if is_rust or is_go:
            blocks = [added[m.end():matches[i + 1].start() if i + 1 < len(matches) else len(added)] for i, m in enumerate(matches)]
        for block in blocks:
            if is_rust:
                if re.search(r"#\[\s*should_panic\b", block):
                    continue
                block = next(rust_functions(block), (None, block))[1]
            if not assertion.search(block):
                out.append(f"{path}: new test cases without any assertion")
                continue
            strong = [line for line in block.splitlines() if assertion.search(line) and not WEAK_ASSERTION.search(line)]
            if not strong:
                out.append(f"{path}: new tests only assert existence/truthiness; assert the behaviour the fix changes")
    return out


def sensitive_matches(text):
    return privacy.matches(text, markers=identity_markers())


def sensitive_findings(label, text, allow=(), *, prose=False, waive=()):
    return privacy.findings(label, text, allow, prose=prose, markers=identity_markers(), waive=waive)


def private_findings(label, text):
    return sensitive_findings(label, text)


def prose_words(text):
    """How many words of prose a reader has to get through: fenced code, quoted lines, HTML comments and tags, headings,
    checklist rows, link targets and the closing or disclosure line do not count, and two CJK characters count as one word."""
    text = re.sub(r"^[ \t]*(```+|~~~+)[^\n]*\n.*?^[ \t]*\1[^\n]*$", " ", text, flags=re.S | re.M)
    text = re.sub(r"<!--.*?-->|</?[A-Za-z][^<>\n]*>", " ", text, flags=re.S)
    text = re.sub(r"\]\([^)]*\)|https?://[^\s\u3000-\u30ff\u3400-\u9fff\uac00-\ud7af\uff00-\uffef]+", " ", text)
    lines = [line for line in text.splitlines() if not re.match(
        r"\s*(>|#{1,6}\s|[-*]\s+\[[ xX]\]|(close[sd]?|fix(e[sd])?|resolve[sd]?)\b[^.]{0,40}#\d+\W*$|_?generated with AI_?$)", line, re.I)]
    text = "\n".join(lines)
    cjk = len(re.findall(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]", text))
    return len(re.findall(r"[A-Za-z0-9_][^\s\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]*", text)) + (cjk + 1) // 2


def description(text):
    """(its sentences, all its words) without code, tables, labels, closing words and a demanded statement about AI. A clause behind a semicolon
    counts as a sentence, an answer of three words such as "No UI changes" does not. The steps of the reproduction count as words only: nobody may cut them to come under the limit."""
    text, codes = re.sub(r"^[ \t]*(```+|~~~+)[^\n]*\n.*?^[ \t]*\1[^\n]*$|<!--.*?-->|^[ \t]*\|.*$|[\ue000-\uf8ff]", "", text, flags=re.S | re.M), []
    text = re.sub(r"`[^`\n]+`", lambda code: codes.append(code[0]) or chr(0xdfff + len(codes)), AI_MARK.sub("", text))
    text = re.sub(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?):?[ \t]+(?:[\w./-]*#\d+|https://github.com/\S+/(?:issues|pull)/\d+)|(?<!\w)#\d+", "", text, flags=re.I)
    start, end = labelled_at(text, REPRODUCE) or (0, 0)
    steps, text = text[start:end], text[:start] + "\n\n" + text[end:]
    text = re.sub(r"^[ \t]*(?:#{1,6}[ \t].*|" + NEXT_LABEL.pattern + ")", "\n", text, flags=re.M)
    rows = []
    for part in re.split(r"\n\s*\n|\n(?=[ \t]*(?:[-*+]|\d+[.)])[ \t])", text):
        for row in SENTENCE_END.split(part):
            shown = re.sub("[\ue000-\uf8ff]", lambda code: codes[ord(code[0]) - 0xe000], row)
            rows.append((" ".join(shown.split()), prose_words(row)))
    return [row for row in rows if row[1] > 3], prose_words(steps) + sum(row[1] for row in rows)


def length_findings(kind, label, text, live=""):
    """Why this public text is too long for its kind (reply, proposal or pr), as a list (owner, 2026-12-23). The description of an open
    pull request may stay as long as `live`, the one its readers have."""
    limit = CONFIG["limits"].get(f"max_{kind}_words")
    if kind == "pr":
        (rows, words), (shown, before) = description(text), description(live)
        most, limit, count, over = max(CONFIG["limits"]["max_pr_sentences"], len(shown)), max(limit, before), len(rows), []
        total = words
        while rows and (len(rows) > most or words > limit):
            sentence, size = rows.pop()
            over.append(f'"{sentence[:90]}"')
            words -= size
        if count <= most and total <= limit:
            return []
        named = ", ".join(over) or "the steps, whose commands belong into a code block"
        return [f"{label} has {count} sentences and {total} words of prose, over the {most} and {limit} allowed. Over are, last first: {named}. "
                "Delete promises about what stays the same and what is not covered, then join the rest; "
                "never delete the reproduction or a statement the repository demands"]
    words = prose_words(text)
    if not limit or words <= limit:
        return []
    return [f"{label} has {words} words, over the {limit} allowed: say what goes wrong, how to reproduce it and the idea of the fix; "
            "the code tells the implementation details"]


AI_MARK = re.compile(
    r"^[\W_]*(?:(?:this|the) \w+ (?:was|is) )?(?:(?:generated|written|created|drafted|made|prepared|assisted) (?:with|by|using) (?:the help of )?(?:an? )?"
    r"\[?(?:AI(?! SDK)|LLMs?|Claude|ChatGPT|GPT|Copilot|Codex|Gemini)(?![A-Za-z0-9])[^\n]{0,60}|AI[- ](?:generated|assisted|written)(?: \w+)?[\W_]*)$"
    r"|^[\W_]*(?:AI|LLM) disclosure\b.*$", re.I | re.M)


def mark_findings(label, text):
    """A line that labels the text as made by AI: many readers stop there, so it goes only where a repository's written
    rules demand it, which ship adds by itself (owner, 2026-12-23). Whoever asks is still answered truthfully."""
    mark = AI_MARK.search(text)
    return [f"{label} labels itself as made by AI ({mark[0].strip()[:80]}); take the line out"] if mark else []


REPRODUCE = r"(?:(?:how|steps|minimal) )?(?:to )?repro\w*(?: \w+)?|steps?\b[^\n:*]*|(?:minimal )?example|before\b[^\n:*]*|use case|where"
FIX = r"(?:the |proposed |suggested )?(?:fix|solution)"
CHANGES = r"(?:the |proposed |suggested )?changes?"


NEXT_LABEL = re.compile(r"#{1,6}[ \t]|(?:[-*][ \t]+)?[*_]{2}[\w /()?-]{1,40}(?::[*_]{2}|[*_]{2}[ \t]*(?::|$))", re.M)
TASK = re.compile(r"[ \t]*[-*][ \t]+\[[ xX]\]")
SENTENCE_END = re.compile(r"(?:(?<=[.!?;])|(?<=[.!?;][\"')*_]))(?<![\s(]\d\.)(?<!e\.g\.)(?<!i\.e\.)(?<!vs\.)\s+|(?<=[。！？；])")


LABELLED_END = re.compile(r"\n\s*\n|\n[ \t]*(?:#{1,6}[ \t]|(?:[-*][ \t]+)?(?:[*_]{2}\w|(?:fix|cause|changes?|tests?|not covered)[ \t]*:))|\Z", re.I)


def labelled_at(text, words):
    """(start, end) of what stands behind a label such as "- **Fix:** …" or below a heading such as "### Fix", up to the next one: the first
    such place with words of ours, an empty one when all are empty or hold only checkboxes, None without the label."""
    found = None
    for match in re.finditer(rf"^[ \t]*(?:[-*][ \t]+|\d+\.[ \t]+|#{{1,6}}[ \t]+)?[*_]{{0,2}}(?:{words})[*_]{{0,2}}[ \t]*(?::[*_]{{0,2}}[ \t]*|$)(.*)", text, re.I | re.M):
        found, start = (0, 0), len(text) - len(text[match.start(1):].lstrip())
        if not match[1].strip() and NEXT_LABEL.match(text, start):
            continue
        end = LABELLED_END.search(text, start).start()
        if without_tasks(text[start:end]):
            return start, end
    return found


def without_tasks(text):
    return "\n".join(line for line in text.splitlines() if not TASK.match(line)).strip()


def labelled(text, words):
    """The words of ours at that place, "" when there are none, None without the label."""
    place = labelled_at(text, words)
    return place and without_tasks(text[slice(*place)])


def focus_findings(label, text, idea=True):
    """Why a proposal, an issue or a PR body misses its point: a reader looks for how to reproduce the problem and for the
    idea of the fix in one sentence (owner, 2026-12-23: 『要让AI抓重点，比如复现步骤，一句话描述清楚改动思路这些』).
    `idea` is off for a description, which has one limit for all its sentences."""
    found, text = [], re.sub(r"<!--.*?-->", "", text, flags=re.S)
    if not labelled(text, REPRODUCE):
        found.append(f"{label} does not show how to reproduce the problem: add '**Reproduce:**' with steps or a snippet ('**Example:**' for a feature, "
                     "'**Where:**' for documentation)")
    fix = labelled(text, FIX) or labelled(text, CHANGES)
    if not fix:
        found.append(f"{label} does not say the idea of the fix: add '**Fix:**' with one sentence")
    elif idea:
        plain = re.sub(r"`[^`\n]*`", "x", re.sub(r"\b(?:e\.g|i\.e|vs|etc)\.", "", fix))
        points = re.split(r"\n[ \t]*(?:[-*]|\d+\.)[ \t]+", "\n" + plain)  # a template's list of changes is one point per line
        if any(re.search(r"[.!?]\s+\S", point.strip()) for point in points) or prose_words(fix) > 40:
            found.append(f"{label} needs more than one short sentence for the idea of the fix; keep the idea, the code tells the rest")
    return found


def disclosure_demanded(item, kind):
    """Whether the saved rules of the item's repository demand a statement about AI use in this kind of text (pr or issue).
    What an issue form asks says nothing about a pull request; any other rule is about pull requests, and about issues
    only when it names them."""
    from factory.oss import policy

    def applies(source, text):
        if policy.FORM_SOURCE.search(source):
            return kind == "issue"
        return kind == "pr" or "pull_request_template" not in source.lower() and bool(re.search(r"\bissues?\b", text, re.I))

    rules = read_json(item.file("policy.json")) or {}
    demands = [(spec.get("source", ""), spec.get("text", "")) for spec in rules.get("disclosure_formats") or []]
    for quote in [*((rules.get("flags") or {}).get("ai_disclosure_format") or []), *policy.disclosure_required(rules)]:
        source, _, text = quote.partition(": ")
        demands.append((source, text))
    return any(applies(source, text) for source, text in demands)


def own_text(item, body, answers=True):
    """The PR body without what the repository's own template says and we have to keep, such as its instructions and its
    checklist, ticked or not. Its headings and labels stay: they say what our words below them are. Without `answers` the lines go
    that fill in a label of the template, such as "**Agent:** ...", since the repository demands them."""
    names = ("pull_request_template.md", "pull_request_template")
    found = [path for folder in (".github", ".", "docs") for path in (item.clone / folder).glob("*") if path.name.lower() in names]
    templates = [path for entry in found for path in (entry.glob("*.md") if entry.is_dir() else [entry])]

    def plain(line):
        return re.sub(r"\[[xX]\]", "[ ]", line.strip())

    template = {plain(line) for path in templates for line in path.read_text(errors="replace").splitlines()} - {""}
    asked = {found[0].strip() for line in template if (found := NEXT_LABEL.match(line)) and not re.search(rf"\b(?:{REPRODUCE}|{FIX}|{CHANGES})\b", found[0], re.I)}
    kept = []
    for line in body.splitlines():
        if not answers and (found := NEXT_LABEL.match(line.strip())) and found[0] in asked and line.strip() != found[0]:
            continue
        if plain(line) in template:
            label = re.match(r"\s*(?:#{1,6}\s.*|(?:[-*]\s+)?([*_]{2})[^*_\n]+\1:?)", line)
            if not label:
                continue
            line = label[0]
        kept.append(line)
    return "\n".join(kept)


def owner_writes(item):
    """Whether the owner writes the description: pr.md is then a draft that is never posted (knip #2680)."""
    from factory.oss import lanes
    from factory.oss.submit import owner_prose

    return bool(item.meta.get("prose_by_owner") or lanes.prose_mode(item.meta.get("repo") or "") == "email-hitl" or owner_prose(item))


def description_too_long(item, *forms):
    """Why pr.md, or one of these forms of it, could not go out for its length. An open pull request may stay as long as its readers see it
    now, whatever our draft says; CommandError when GitHub does not show it."""
    from factory.core import provenance, verdicts

    if owner_writes(item) or not forms and item.meta.get("pr_url") and not provenance.new_text(item):
        return []
    live = (gh_json("pr", "view", item.meta["pr_url"], "--json", "body") or {}).get("body") if item.meta.get("pr_url") else ""
    live, *own = [own_text(item, text or "", answers=False) for text in (live, *(parse_pr_md(form)[1] for form in forms or [verdicts.markdown_text(item.file("pr.md")) or ""]))]
    return list(dict.fromkeys(why for text in own for why in length_findings("pr", "pr.md", text, live)))


def text_findings(kind, label, text, demanded=False, live=""):
    """Everything that keeps this public text from going out as it is (kind: reply, proposal, issue or pr). `demanded`
    says that the repository's rules demand an AI statement; they never do so for a comment."""
    focus = focus_findings(label, text, idea=kind != "pr") if kind != "reply" else []
    mark = [] if demanded and kind in {"issue", "pr"} else mark_findings(label, text)
    return length_findings("proposal" if kind == "issue" else kind, label, text, live) + focus + mark


def prose_findings(label, text, allowed_lines=(), allow=(), waive=(), wording=True):
    """Private data and, unless `wording` is off, phrases to rewrite. It is off only for text somebody else published."""
    fails, soft = sensitive_findings(label, text, allow, prose=True, waive=waive), []
    if not wording:
        return [privacy.redact(f) for f in fails], soft
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line in allowed_lines:
            continue
        for rx, why in HARD_AI_TELLS + (CODE_ATTRIBUTION if label.startswith("commit ") else []):
            if rx.search(line):
                fails.append(f"{label}: {why}: {line[:120]}")
        for rx in SOFT_TELLS:
            m = rx.search(line)
            if m:
                soft.append(f"{label}: '{m.group(0)}' in: {line[:100]}")
    em_dashes = text.count("—")
    if em_dashes > 2:
        soft.append(f"{label}: {em_dashes} em dashes")
    emoji = EMOJI.findall(text)
    if emoji:
        soft.append(f"{label}: emoji {''.join(emoji[:5])}")
    return [privacy.redact(f) for f in fails], [privacy.redact(s) for s in soft]


def parse_pr_md(text):
    lines = text.splitlines()
    if not lines or not lines[0].startswith("# "):
        return None, text
    return lines[0][2:].strip(), "\n".join(lines[1:]).strip() + "\n"


def follows_convention(path, tracked):
    """A build-style directory is fine where upstream already commits one in sibling directories,
    e.g. Knip's fixtures/plugins/<name>/node_modules. Secrets and editor droppings never are."""
    parts = path.split("/")
    if JUNK_PATH.search(parts[-1]):
        return False
    junk = next((i for i, part in enumerate(parts[:-1]) if JUNK_PATH.search(part + "/")), None)
    if junk is None or parts[junk] not in CONVENTIONAL_DIRS:
        return False
    prefix = parts[:max(junk - 1, 0)]
    for other in tracked:
        segments = other.split("/")
        if len(segments) > junk and segments[junk] == parts[junk] and segments[:len(prefix)] == prefix:
            return True
    return False


def check(item):
    from factory.core import lean, prtext, words

    meta, clone = item.meta, item.clone
    limits = CONFIG["limits"]
    fails, warns, soft = [], [], []
    base = item.merge_base()
    branch = meta["branch"]
    diff = git(clone, "diff", "--unified=0", "--no-color", "--no-ext-diff", f"{base}..{branch}")
    files = parse_diff(diff)
    stats = {"files": len(files), "added": 0, "removed": 0, "src_comments": 0, "test_comments": 0}

    if not files:
        fails.append("branch has no changes against its merge base")

    touched_test = False
    tracked, new_comments = None, []
    for path, d in files.items():
        is_test = bool(TEST_PATH.search(path))
        is_doc = bool(DOC_PATH.search(path))
        generated = is_generated(path, meta)
        touched_test |= is_test
        if LOCKFILES.search(path) and not meta.get("allow_lockfile"):
            fails.append(f"lockfile changed: {path} (set allow_lockfile with a reason if a dependency change is the point of the PR)")
        if not d["deleted"] and JUNK_PATH.search(path):
            if tracked is None:
                tracked = git(clone, "ls-tree", "-r", "--name-only", base).splitlines()
            if follows_convention(path, tracked):
                warns.append(f"{path} sits in a directory upstream already commits (repo convention)")
            else:
                fails.append(f"editor/build/secret artifact in diff: {path}")
        if generated:
            stats["generated_lines"] = stats.get("generated_lines", 0) + len(d["added"]) + d["removed"]
        elif not (LOCKFILES.search(path) or SNAPSHOT_PATH.search(path)):
            stats["added"] += len(d["added"])
            stats["removed"] += d["removed"]
            inline = 0
            if not is_test and path.endswith(".rs"):
                head_start = rust_test_module_start(clone, branch, path)
                base_start = rust_test_module_start(clone, base, path)
                inline += sum(1 for n in d["added_at"] if head_start and n >= head_start)
                inline += sum(1 for n in d["removed_at"] if base_start and n >= base_start)
                d["inline_test_from"] = head_start
            key = "test_lines" if is_test else "doc_lines" if is_doc else "src_lines"
            stats[key] = stats.get(key, 0) + len(d["added"]) + d["removed"] - inline
            if inline:
                touched_test = True
                stats["test_lines"] = stats.get("test_lines", 0) + inline
                stats["inline_rust_test_lines"] = stats.get("inline_rust_test_lines", 0) + inline
        if is_doc or generated:
            continue
        inline_from = d.get("inline_test_from")
        replaced = {}
        for h, text in zip(d["removed_hunk"], d["removed_text"]):
            if is_comment(path, text):
                replaced[h] = replaced.get(h, 0) + 1
        for at, h, line in zip(d["added_at"], d["added_hunk"], d["added"]):
            s = line.strip()
            in_inline_tests = bool(inline_from and at >= inline_from)
            if re.search(r"\b(TODO|FIXME|XXX|HACK)\b", s):
                fails.append(f"{path}: new TODO/FIXME: {s[:100]}")
            comment = comment_text(path, line)
            if comment:
                if DIRECTIVE.search(comment):
                    warns.append(f"{path}: lint/type directive added: {s[:100]}")
                elif replaced.get(h, 0) > 0:
                    replaced[h] -= 1
                    warns.append(f"{path}: edited an existing comment: {s[:100]}")
                else:
                    stats["test_comments" if is_test or in_inline_tests else "src_comments"] += 1
                    if not (is_test or in_inline_tests or h in replaced):  # a longer version of an old one is uncertain
                        new_comments.append((path, at, s, comment))
                for rx, why in HARD_AI_TELLS + CODE_ATTRIBUTION:
                    if rx.search(comment):
                        fails.append(f"{path}: {why} in comment: {comment[:100]}")
            if not (is_test or in_inline_tests) and re.search(r"\bconsole\.(log|debug)\(|^\s*debugger;?\s*$", line):
                fails.append(f"{path}: debug statement: {s[:100]}")
            if is_test and re.search(r"\b(it|test|describe)(?:\s*\.\s*\w+)*?\s*\.\s*only\s*(?:\(|\.)|\b(fit|fdescribe)\s*(?:\(|\.)", line):
                fails.append(f"{path}: focused test left in: {s[:100]}")

    weak = weak_tests(files, clone=clone, ref=branch)
    stats["weak_test_files"] = len(weak)
    fails.extend(weak)
    fails.extend(lean.refusals(item, files, base, new_comments))

    size = stats["added"] + stats["removed"]
    src = stats.get("src_lines", 0)
    hard_cap = limits["max_diff_lines_large"] if meta.get("kind") == "large" else limits["max_diff_lines"]
    if src > hard_cap:
        fails.append(f"{src} changed source lines (cap {hard_cap}); split it, or mark kind=large with maintainer buy-in")
    elif src > limits["warn_diff_lines"]:
        warns.append(f"{src} changed source lines; make sure every line serves the issue")

    if not touched_test and not meta.get("no_test_reason") and not lean.proven(item):
        fails.append("no test file changed: add the one test that is red without the fix, or prove it with a probe in evidence/ (docs/repairs.md, Tests the gate refuses)")

    ws = git(clone, "diff", "--check", f"{base}..{branch}", check=False)
    if ws:
        fails.append("whitespace errors: " + ws.splitlines()[0][:120])

    commits = git(clone, "log", "--format=%H%x00%an%x00%ae%x00%cn%x00%ce%x00%B%x1e", f"{base}..{branch}").split("\x1e")
    commits = [c.strip("\n") for c in commits if c.strip()]
    if len(commits) > 3:
        warns.append(f"{len(commits)} commits on branch; squash noise commits unless the repo wants them")
    public = published.on_pr_branch(item, base)
    for c in commits:
        sha, name, email, cname, cemail, body = c.split("\x00", 5)
        accepted = {CONFIG["git_email"], *CONFIG.get("git_email_previous", [])}
        if email not in accepted and sha not in public:
            fails.append(f"commit {sha[:9]} author does not match the configured public identity")
        if cemail not in accepted and sha not in public:
            fails.append(f"commit {sha[:9]} committed as an unexpected public identity")
        fails += privacy.findings(f"commit {sha[:9]} identity", f"{name} {email} {cname} {cemail}", tuple(meta.get("sensitive_allow", [])),
                                  markers=identity_markers(), waive=published.identity_waiver([1] if sha in public else []))
        # A maintainer's or bot's own commit on the PR branch is not ours to reword (node-saml #531); one of ours still is.
        theirs = sha in public and email not in accepted and cemail not in accepted
        f, s = prose_findings(f"commit {sha[:9]}", body, (), tuple(meta.get("sensitive_allow", [])), wording=not theirs,
                              waive=published.identity_waiver(published.trailer_lines(body) if sha in public else []))
        fails += f
        soft += s

    pr_md = item.file("pr.md")
    if pr_md.exists():
        title, body = parse_pr_md(pr_md.read_text())
        if title is None:
            fails.append("pr.md must start with '# <PR title>' followed by the exact PR body")
        else:
            if len(title) > 80:
                warns.append(f"PR title is {len(title)} chars")
            pattern = meta.get("title_pattern")
            if pattern and not re.search(pattern, title):
                fails.append(f"PR title does not match repo convention {pattern!r}: {title}")
            f, s = prose_findings("pr.md", title + "\n" + body, (), tuple(meta.get("sensitive_allow", [])))
            fails += f
            soft += s
            if not owner_writes(item):
                own = own_text(item, body)
                try:
                    fails += description_too_long(item)
                except CommandError:
                    warns.append("GitHub did not show the live description, so the length of pr.md is compared only when it is edited")
                (warns if meta.get("pr_url") else fails).extend(
                    text_findings("pr", "pr.md", own, disclosure_demanded(item, "pr"), live=own) + prtext.findings(item, own))
            if meta.get("issue") and meta.get("target", "issue") == "issue" and str(meta["issue"]) not in body and meta.get("line") == "oss":
                warns.append(f"PR body does not reference issue #{meta['issue']}")
    else:
        fails.append("pr.md missing")

    fails += words.too_long(item)
    if len(soft) > limits["max_soft_slop_hits"]:
        fails.append(f"{len(soft)} filler/AI-style phrases (cap {limits['max_soft_slop_hits']}); rewrite plainly")
    elif soft:
        warns.extend(soft)
    from factory.core import leaks, privacy_git

    try:
        head = git(clone, "rev-parse", branch)
        # Exclude only public history: a stacked item's lower branch is local, and the scan treats
        # content a merge keeps from an excluded parent as already public.
        public_base = git(clone, "merge-base", f"origin/{meta.get('base', 'main')}", head)
        fails += privacy_git.scan(clone, [head, "^" + public_base], names=[branch],
                                  allow=tuple(meta.get("sensitive_allow", [])),
                                  binary_reviewed=meta.get("binary_reviewed"), item_dir=item.dir, on_pr_branch=public)
    except (ValueError, OSError, TimeoutError, RuntimeError):
        fails.append("outgoing privacy scan incomplete; publishing blocked")
    if pr_md.exists():
        fails += leaks.scan(text=pr_md.read_text(), item_dir=item.dir, label="pr.md")
    fails = list(dict.fromkeys(privacy.redact(f) for f in fails))
    warns = [privacy.redact(w) for w in warns]
    soft = [privacy.redact(s) for s in soft]

    return {"ok": not fails, "fails": fails, "warns": warns, "soft": soft, "stats": stats, "diff_lines": size}
