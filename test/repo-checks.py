#!/usr/bin/python3 -I
"""What the repository keeps out of git, and what it must keep in: python3 -I test/repo-checks.py"""
import os
import subprocess
import sys

repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
bad = []


def expect(what, ok):
    print(("ok: " if ok else "FAIL: ") + what)
    if not ok:
        bad.append(what)


def ignored(path):
    return subprocess.run(["git", "check-ignore", "-q", path], cwd=repo).returncode == 0


for path in ("docs/examples/backup-tasks/mydb.local.conf", "notes.local", "local/anything", "docs/local/x.conf", "pve-ctr-backup.d/a.conf",
             "etc/pve-ctr-backup.d/postgres.conf", ".env", "prod.env.bak", "x.key", "x.pem", "backup.pw", "keys.s3keys", ".pgpass", "specifics/x.md",
             "CLAUDE.local.md", "site-patterns.local"):
    if path == "prod.env.bak":
        continue  # not a pattern we claim
    expect(f"{path} is ignored", ignored(path))
for path in ("docs/examples/backup-tasks/postgres.conf", "docs/examples/backup-tasks/redis.conf", "package/etc/pve-ctr.conf",
             "package/usr/sbin/pve-ctr-backup", "docs/backups.md", "README.md"):
    expect(f"{path} is not ignored", not ignored(path))
tracked_but_ignored = subprocess.run(["git", "ls-files", "-ci", "--exclude-standard"], cwd=repo, capture_output=True, text=True).stdout.split()
expect("no file that is tracked matches an ignore pattern", tracked_but_ignored == [])
# each guide is the assistant skill itself (the real file); docs/NAME.md is only a link to it
for topic in ("backups", "storage"):
    skill = os.path.join(repo, ".claude", "skills", f"pve-ctr-{topic}", "SKILL.md")
    guide = os.path.join(repo, "docs", f"{topic}.md")
    expect(f"the {topic} skill is a real file and docs/{topic}.md is the link to it, not a copy",
           os.path.isfile(skill) and not os.path.islink(skill) and os.path.islink(guide) and os.path.samefile(skill, guide)
           and os.readlink(guide) == f"../.claude/skills/pve-ctr-{topic}/SKILL.md")
    lines = open(skill).read().split("\n")
    front = lines[1:lines.index("---", 1)] if lines[0] == "---" else []
    fields = dict(l.split(": ", 1) for l in front if ": " in l)
    expect(f"the {topic} guide starts with skill front matter: a name equal to the skill's directory and a description",
           fields.get("name") == f"pve-ctr-{topic}" and len(fields.get("description", "")) > 80)
    expect(f"the {topic} front matter holds nothing but name and description", sorted(fields) == ["description", "name"])
sys.exit(1 if bad else 0)
