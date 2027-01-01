"""Which files a shell command plainly writes: the guard refuses those that are rules of the factory.

It reads redirections, the usual tools that write, and git commands that change a checkout, and it follows `cd`. A path from a
variable or a script it cannot know, and it does not try: the scheduler compares the files themselves (rulelock.enforce)."""
import os
import pathlib
import re
import shlex

HEREDOC = re.compile(r"<<-?\s*(?P<mark>['\"]?)(?P<word>\w+)(?P=mark)(?P<rest>[^\n]*)\n.*?^\s*(?P=word)[ \t]*$", re.S | re.M)
QUOTED = re.compile(r"""\\.|'[^']*'|"(?:\\.|[^"\\])*" """.strip(), re.S)
OPERATORS = ";&|()<>\n"
# A quoted operator is text (grep '>' file): it travels through the lexer as a character no command uses.
HIDE = {ord(char): 0xE000 + number for number, char in enumerate(OPERATORS)}
SHOW = {code: char for char, code in HIDE.items()}
PREFIXES = {"sudo", "env", "command", "nohup", "time", "exec", "then", "do", "else", "elif", "if", "while", "!", "{", "}", "nice", "timeout", "xargs"}
READERS = {"cat", "ls", "less", "head", "tail", "grep", "rg", "stat", "wc", "diff", "file", "find", "test", "[", "echo", "readlink", "realpath", "sha256sum"}
# Git commands that rewrite files without naming them.
WHOLE_TREE = {"apply", "am", "merge", "rebase", "revert", "cherry-pick", "pull", "switch", "read-tree", "update-index", "update-ref", "filter-branch"}
# Options of git and commit whose next word is no path.
VALUED = {"-m", "--message", "-F", "--file", "--author", "--source", "-s", "-b", "-B"}


def words_of(command):
    """The command as words and operators; None when the shell syntax is beyond this reader."""
    text = QUOTED.sub(lambda found: found.group().translate(HIDE), HEREDOC.sub(lambda found: found.group("rest") + "\n", command))
    lexer = shlex.shlex(text, posix=True, punctuation_chars=OPERATORS)
    lexer.whitespace, lexer.whitespace_split = " \t\r", True
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:
        return None


def resolve(word, cwd):
    word = re.sub(r"^\$\{?HOME\}?(?=/|$)", "~", word)
    if (cwd is None and not word.startswith(("/", "~"))) or "$" in word or "`" in word:
        return None
    return pathlib.Path(os.path.normpath(os.path.join(str(cwd or "/"), os.path.expanduser(word))))


def checkout_of(folder):
    return next((path for path in (folder, *folder.parents) if (path / ".git").exists()), None) if folder else None


def git_writes(args, cwd):
    while args and args[0].startswith("-"):
        flag = args.pop(0)
        if flag == "-C" and args:
            cwd = resolve(args.pop(0), cwd)
        elif flag in {"-c", "--git-dir", "--work-tree"} and args:
            args.pop(0)
    root = checkout_of(cwd)
    if not args or root is None:
        return []
    verb, rest = args[0], args[1:]
    plain = [word for before, word in zip([""] + rest, rest) if not word.startswith("-") and before not in VALUED]
    if "--abort" in rest or "--quit" in rest:
        return []
    if verb in WHOLE_TREE or (verb == "stash" and plain[:1] and plain[0] in {"pop", "apply"}):
        return [root]
    if verb == "reset":
        return [root] if {"--hard", "--merge", "--keep"} & set(rest) else []
    if verb == "checkout" and "--" not in rest and not any((resolve(word, cwd) or root).exists() for word in plain):
        return [root] if plain else []
    if verb in {"checkout", "restore", "rm", "mv", "commit"}:
        return [resolve(word.replace(":/", str(root) + "/", 1), cwd) for word in plain]
    return []


def segment_writes(words, cwd):
    while words and (words[0] in PREFIXES or re.match(r"[A-Za-z_]\w*=", words[0]) or re.match(r"\d+[smh]?$|-\w+$", words[0])):
        words = words[1:]
    if not words:
        return []
    tool, args = os.path.basename(words[0]), words[1:]
    if tool == "git":
        return git_writes(list(args), cwd)
    paths = [word for word in args if not word.startswith("-")]
    if tool in {"sed", "perl"}:
        paths = paths if any(re.match(r"-[A-Za-z]*i|--in-place", word) for word in args) else []
    elif tool in {"cp", "install", "ln", "rsync"}:
        named = [value for flag, value in zip(args, args[1:]) if flag in {"-t", "--target-directory"}]
        target = resolve((named or paths[-1:] or ["$"])[0], cwd)
        if target is None:
            return []
        if target.is_dir():  # what lands there keeps its name
            return [target / os.path.basename(word.rstrip("/")) for word in paths if resolve(word, cwd) != target]
        return [target]
    elif tool == "patch":
        paths = paths[:1] or ["."]
    elif tool == "dd":
        paths = [word[3:] for word in args if word.startswith("of=")]
    elif tool not in {"tee", "mv", "rm", "truncate", "touch", "unlink", "shred", "rmdir", "chmod"}:
        # Running the release script is a release, and only the owner's session does that.
        return [resolve(word, cwd) for word in words if word.endswith("release/ship.sh")] if tool not in READERS else []
    return [resolve(word, cwd) for word in paths]


def written(command, cwd):
    """The paths this command plainly writes, as absolute paths; a git command that rewrites a whole checkout names its root."""
    tokens, cwd = words_of(command) or [], pathlib.Path(cwd)
    found, words, outer = [], [], []
    tokens = iter(tokens + [";"])
    for token in tokens:
        if not re.match(r"[;&|()<>\n]+$", token):
            words.append(token.translate(SHOW))
        elif ">" in token or "<" in token:
            target = next(tokens, "").translate(SHOW)
            if ">" in token and not (token.endswith("&") and re.match(r"(?:\d+|-)$", target)):
                found.append(resolve(target, cwd))
        else:
            if words[:1] and words[0] in {"cd", "pushd"}:
                cwd = resolve(words[1], cwd) if len(words) > 1 and words[1] != "-" else None
            else:
                found += segment_writes(words, cwd)
            words = []
            for char in token:
                if char == "(":
                    outer.append(cwd)
                elif char == ")" and outer:
                    cwd = outer.pop()
    return [path for path in found if path is not None and (path.exists() or path.parent.exists())]
