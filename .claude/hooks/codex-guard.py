#!/usr/bin/python3
"""Codex PreToolUse: apply the deny rules in .claude/settings.json to Codex as well.

One list for both tools, so they cannot drift apart. Read rules are checked for commands that print
or copy files, not for programs that use them. A speed bump, not a sandbox: .codex/config.toml adds
sandbox denies where a repository has secret files.
"""
import json
import os
import re
import shlex
import sys

ROOT = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
READERS = set("awk base64 bat cat cp cut diff egrep fgrep grep head hexdump jq less more mv nl od rg "
              "sed sort strings tac tail tee uniq xxd".split())
SHELLS = {"bash", "dash", "sh", "zsh"}


def command_rule(pattern):
    """Claude's Bash(...) wildcard: * is any text, and a trailing " *" also matches no arguments."""
    tail = ""
    if pattern.endswith(" *"):
        pattern, tail = pattern[:-2], r"(\s.*)?"
    return re.compile(".*".join(map(re.escape, pattern.split("*"))) + tail, re.S)


def path_rule(pattern):
    if pattern.startswith("~/"):
        pattern = os.path.expanduser(pattern)
    elif pattern.startswith("//"):
        pattern = pattern[1:]
    elif not pattern.startswith("**/"):
        pattern = ROOT + "/" + re.sub(r"^\.?/", "", pattern)
    out = ""
    for part in re.split(r"(/\*\*$|\*\*/|\*\*|\*)", pattern):
        out += {"/**": "(/.*)?", "**/": "(.*/)?", "**": ".*", "*": "[^/]*"}.get(part, re.escape(part))
    return re.compile(out, re.S)


def load_rules():
    with open(os.path.join(ROOT, ".claude", "settings.json"), encoding="utf-8") as f:
        deny = json.load(f)["permissions"]["deny"]
    rules = {"Bash": [], "Read": [], "Edit": []}
    for text in deny:
        m = re.fullmatch(r"(Bash|Read|Edit)\((.*)\)", text, re.S)
        if m:
            rules[m[1]].append((text, (command_rule if m[1] == "Bash" else path_rule)(m[2])))
    return rules


def match_path(rules, word, cwd):
    path = os.path.normpath(os.path.join(cwd, os.path.expanduser(word)))
    for candidate in {path, os.path.realpath(path)}:
        for text, rule in rules:
            if rule.fullmatch(candidate):
                return text
    return None


def simple_commands(command):
    lexer = shlex.shlex(command.replace("\\\n", ""), posix=True, punctuation_chars="|;&<>()\n")
    lexer.whitespace, lexer.whitespace_split, lexer.commenters = " \t\r", True, ""
    words = []
    for token in lexer:
        if re.fullmatch(r"[|;&()\n]+", token):
            yield words
            words = []
        else:
            words.append(token)
    yield words


def check_command(rules, command, cwd, depth=0):
    for words in simple_commands(command):
        while words and (re.match(r"[A-Za-z_]\w*=", words[0]) or words[0] in ("command", "env", "sudo")):
            words = words[1:]
        if not words:
            continue
        line, program = " ".join(words), os.path.basename(words[0])
        for text, rule in rules["Bash"]:
            if rule.fullmatch(line):
                return text
        if program in SHELLS and depth < 4:
            for flag, script in zip(words[1:], words[2:]):
                if re.fullmatch(r"-[A-Za-z]*c", flag):
                    hit = check_command(rules, script, cwd, depth + 1)
                    if hit:
                        return hit
        for i, word in enumerate(words[1:], 1):
            if program in READERS or words[i - 1] == "<":
                hit = match_path(rules["Read"], word, cwd)
                if hit:
                    return hit
        if program == "cd" and len(words) > 1:
            cwd = os.path.join(cwd, os.path.expanduser(words[1]))
    return None


def decide(event):
    rules = load_rules()
    cwd = event.get("cwd") or ROOT
    command = event["tool_input"]["command"]
    if event["tool_name"] == "Bash":
        return check_command(rules, command, cwd)
    for name in re.findall(r"^\*\*\* (?:Add File|Delete File|Update File|Move to): (.+)$", command, re.M):
        hit = match_path(rules["Edit"] + rules["Read"], name, cwd)
        if hit:
            return hit
    return None


if __name__ == "__main__":
    try:
        found = decide(json.load(sys.stdin))
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as error:
        found = "could not check this command (%s); use a simpler one" % type(error).__name__
    if found:
        print("Blocked by .claude/settings.json: " + found, file=sys.stderr)
        sys.exit(2)
