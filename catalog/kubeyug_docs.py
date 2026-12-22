#!/usr/bin/env python3
"""Kubeyug docs: official docs, Helm settings and CRDs of Kubernetes tools in one place.

  plan REQUEST               turn a request into install steps, fetching what it needs
  build [TOOL ...]           collect the tools listed in tools.yaml (all of them by default)
  tools                      list the collected tools and versions
  search WORDS [--tool T]    search docs, settings and CRD fields together
  setting TOOL PATH          show one Helm setting and everything below it
  crd KIND [FIELD]           show a CRD and its fields
  check KUBERNETES_VERSION   which tools are tested on that Kubernetes version

Needs Python 3.9+, PyYAML and git.
"""
import argparse
import fnmatch
import json
import re
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent


class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """Reads a bare `=` as text. PyYAML rejects it, and Prometheus CRDs use it as a match type."""


Loader.add_constructor("tag:yaml.org,2002:value", lambda loader, node: node.value)

CRD_FIELD_DEPTH = 6
FORMAT = "3"  # raise this when the database layout changes, so old databases are rebuilt
STOP_WORDS = set("a an and are can do does for from how i in is it my of on or set the to what when with".split())

SCHEMA = """
CREATE TABLE meta(format TEXT);
CREATE TABLE tools(name TEXT PRIMARY KEY, title TEXT, purpose TEXT, version TEXT,
  chart TEXT, chart_version TEXT, info TEXT);
CREATE TABLE settings(tool TEXT, path TEXT, type TEXT, default_value TEXT, description TEXT,
  examples TEXT, url TEXT, PRIMARY KEY(tool, path));
CREATE TABLE crds(tool TEXT, kind TEXT, name TEXT, api_group TEXT, scope TEXT, versions TEXT,
  url TEXT, PRIMARY KEY(tool, name));
CREATE TABLE crd_fields(tool TEXT, kind TEXT, crd TEXT, version TEXT, path TEXT, type TEXT, required INT,
  description TEXT, PRIMARY KEY(tool, crd, version, path));
CREATE TABLE docs(tool TEXT, title TEXT, heading TEXT, body TEXT, url TEXT, site_url TEXT);
CREATE VIRTUAL TABLE search USING fts5(tool UNINDEXED, what UNINDEXED, name, body, url UNINDEXED,
  tokenize="porter unicode61");
"""


# ---------- sources ----------

def fetch(repo, ref, paths, cache):
    """Check out the given paths of one ref of a GitHub repository and return (folder, commit)."""
    folder = cache / f"{repo.replace('/', '__')}@{ref}"
    git = ["git", "-C", str(folder)]
    done, wanted_paths = folder / ".git" / "kubeyug-done", "\n".join(sorted(paths)) + "\n"
    if not done.exists() or done.read_text() != wanted_paths:
        if not (folder / ".git").exists():
            folder.mkdir(parents=True, exist_ok=True)
            subprocess.run(git + ["init", "-q"], check=True)
            subprocess.run(git + ["remote", "add", "origin", f"https://github.com/{repo}"], check=True)
        # Only the files under `paths` are downloaded.
        subprocess.run(git + ["sparse-checkout", "set", "--no-cone", "--stdin"], input=wanted_paths, text=True, check=True)
        refspec = ref if re.fullmatch(r"[0-9a-f]{40}", ref) else f"refs/tags/{ref}"
        subprocess.run(git + ["fetch", "-q", "--depth", "1", "--filter=blob:none", "origin", refspec], check=True)
        subprocess.run(git + ["checkout", "-q", "--force", "--detach", "FETCH_HEAD"], check=True)
        done.write_text(wanted_paths)
    commit = subprocess.run(git + ["rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    return folder, commit


def needed_paths(tool, recipe):
    """Return the files and folders to download, per source."""
    paths = {key: {"/" + p for p in s.get("paths", [])} for key, s in tool["sources"].items()}
    quoted = [*tool.get("notes", []), tool["kubernetes"]["evidence"], *recipe.get("options", {}).values(),
              *recipe.get("first_use", [])]
    for item in [*tool["values"], tool["chart_file"], *quoted]:
        paths[item["source"]].add("/" + item["file"])
        if item.get("schema"):
            paths[item["source"]].add("/" + item["schema"])
    for item in tool["crds"]:
        paths[item["source"]].add("/" + item["glob"])
    for item in tool["docs"]:
        paths[item["source"]].update(f"/{item['root']}/{p}" for p in item.get("include", ["**"]))
        if item.get("includes", {}).get("folder", ".") != ".":
            paths[item["source"]].add(f"/{item['includes']['folder']}/")
    return paths


class Source:
    def __init__(self, repo, ref, paths, cache):
        self.repo, self.ref = repo, ref
        self.folder, self.commit = fetch(repo, ref, paths, cache)

    def read(self, file):
        return (self.folder / file).read_text(encoding="utf-8")

    def url(self, file, line=None):
        # ?plain=1 makes line links work on Markdown, which GitHub otherwise renders.
        plain = "?plain=1" if line and file.endswith(".md") else ""
        return f"https://github.com/{self.repo}/blob/{self.ref}/{file}{plain}" + (f"#L{line}" if line else "")


def substitute(text, replacements):
    for old, new in (replacements or {}).items():
        text = text.replace(old, str(new))
    return text


# ---------- Helm settings ----------

def clean_comment(lines):
    out = []
    for line in lines:
        line = re.sub(r"^\s*#+ ?", "", line).rstrip()
        if re.match(r"\+docs:|@default|@section|@ignored|@raw", line.strip()):
            continue
        out.append(re.sub(r"^-- ?", "", line))
    return "\n".join(out).strip()


def json_type(value):
    return {dict: "object", list: "array", str: "string", bool: "boolean", int: "integer",
            float: "number", type(None): "null"}.get(type(value), "string")


def read_values(text):
    """Yield every key in a values.yaml with its default, comments and line number."""
    lines = text.splitlines()

    def is_comment(i):
        return 0 <= i < len(lines) and lines[i].lstrip().startswith("#")

    def indent(i):
        return len(lines[i]) - len(lines[i].lstrip())

    def comment_above(row, column):
        start = row
        # Deeper comments are examples for the previous key, not a description of this one.
        while is_comment(start - 1) and indent(start - 1) <= column:
            start -= 1
        return start

    constructor = Loader("")

    def walk(node, prefix):
        pairs = [(k, v) for k, v in node.value if k.tag != "tag:yaml.org,2002:merge"]
        for key, value in pairs:
            row, column = key.start_mark.line, key.start_mark.column
            path = prefix + (str(key.value).replace(".", "\\."),)
            default = constructor.construct_object(value, deep=True)
            has_children = isinstance(value, yaml.MappingNode) and value.value
            examples = []
            if not has_children:
                last = value.end_mark.line - (1 if value.end_mark.column == 0 and value.end_mark.line > row else 0)
                nxt = max(last, row) + 1
                block = []
                while is_comment(nxt) and indent(nxt) >= column:
                    block.append(nxt)
                    nxt += 1
                # Comments that touch the next key at its own indentation describe that key.
                if nxt < len(lines) and lines[nxt].strip():
                    while block and indent(block[-1]) <= indent(nxt):
                        block.pop()
                examples = [lines[i] for i in block]
            above = clean_comment(lines[comment_above(row, column):row])
            inline = re.search(r"\s#\s+(.+)$", lines[row]) if not has_children and "#" in lines[row] else None
            if inline and isinstance(value, yaml.ScalarNode) and value.end_mark.line == row \
                    and value.end_mark.column <= inline.start() + 1:
                above = (above + "\n" + inline.group(1)).strip()
            yield {"path": ".".join(path), "type": json_type(default),
                   "default": None if has_children else json.dumps(default, ensure_ascii=False, default=str),
                   "description": above, "examples": clean_comment(examples), "line": row + 1}
            if has_children:
                yield from walk(value, path)

    root = yaml.compose(text, Loader=Loader)
    if root:
        yield from walk(root, ())


def read_schema(schema):
    """Yield settings from a values.schema.json. It lists keys that values.yaml only shows commented out."""
    def resolve(node):
        while "$ref" in node:
            target = schema
            for part in node["$ref"].lstrip("#/").split("/"):
                target = target[part]
            node = {**target, **{k: v for k, v in node.items() if k != "$ref"}}
        return node

    def walk(node, prefix):
        for name, child in resolve(node).get("properties", {}).items():
            child = resolve(child)
            path = prefix + (name.replace(".", "\\."),)
            kind = child.get("type", "")
            yield {"path": ".".join(path), "type": "/".join(kind) if isinstance(kind, list) else kind,
                   "default": json.dumps(child["default"]) if "default" in child else None,
                   "description": child.get("description", ""), "examples": ""}
            yield from walk(child, path)
    yield from walk(schema, ())


# ---------- CRDs ----------

def crd_fields(schema):
    """Yield the fields of a CRD's schema, down to CRD_FIELD_DEPTH levels."""
    def walk(node, prefix, depth):
        while node.get("type") == "array":
            node = node.get("items") or {}
        required = set(node.get("required", []))
        children = [(n, c, n in required) for n, c in (node.get("properties") or {}).items()]
        extra = node.get("additionalProperties")
        if isinstance(extra, dict) and extra.get("properties"):
            children.append(("<name>", extra, False))
        for name, child, needed in children:
            path = f"{prefix}.{name}" if prefix else name
            kind = child.get("type") or ("int-or-string" if child.get("x-kubernetes-int-or-string") else "")
            if kind == "array":
                kind = f"array of {(child.get('items') or {}).get('type', 'any')}"
            text = child.get("description", "")
            if child.get("enum"):
                text += "\nAllowed: " + ", ".join(map(str, child["enum"]))
            if "default" in child:
                text += "\nDefault: " + json.dumps(child["default"])
            yield path, kind, needed, text.strip()
            if depth < CRD_FIELD_DEPTH:
                yield from walk(child, path, depth + 1)
    for part in ("spec", "status", "data"):
        if part in (schema.get("properties") or {}):
            node = {"properties": {part: schema["properties"][part]}, "required": schema.get("required", [])}
            yield from walk(node, "", 1)


# ---------- docs ----------

def split_markdown(text, fallback):
    """Return the page title and its sections as (heading, body, first line)."""
    title, lines, start = None, text.splitlines(), 0
    if lines and lines[0] in ("---", "+++"):
        end = next((i for i, l in enumerate(lines[1:], 1) if l == lines[0]), 0)
        for line in lines[1:end]:
            match = re.match(r"title\s*[:=]\s*[\"']?(.*?)[\"']?\s*$", line)
            title = title or (match and match.group(1))
        start = end + 1
    sections, heading, body, first, fence = [], "", [], start, None
    for i, line in enumerate(lines[start:], start):
        mark = re.match(r"\s*(?:>\s*)*(```+|~~~+)", line)
        if mark:
            if fence is None:
                fence = mark.group(1)
            elif mark.group(1).startswith(fence):
                fence = None
        head = None if fence else re.match(r"(#{1,4})\s+(.+?)\s*#*\s*$", line)
        if head:
            sections.append((heading, "\n".join(body).strip(), first + 1))
            heading, body, first = re.sub(r"\s*\{#.*?\}$", "", head.group(2)), [], i
            title = title or (heading if len(head.group(1)) == 1 else None)
        else:
            body.append(line)
    sections.append((heading, "\n".join(body).strip(), first + 1))
    title = title or next((s[0] for s in sections if s[0]), None) or fallback
    return title, [s for s in sections if s[1]]


def inline_includes(text, spec, source, depth=0):
    """Replace a docs site's include markers with the included file, so examples are searchable too."""
    rule = spec.get("includes")
    if not rule or depth > 3:
        return text

    def insert(match):
        file = source.folder / rule["folder"] / (match.group(1) + rule.get("suffix", ""))
        if not file.is_file():
            return match.group(0)
        return inline_includes(file.read_text(encoding="utf-8").strip(), spec, source, depth + 1)
    return re.sub(rule["pattern"], insert, text)


def site_address(base, relative):
    page = re.sub(r"(^|/)(README|_?index)$", r"\1", re.sub(r"\.md$", "", relative))
    return base + (page.rstrip("/") + "/" if page else "")


def wanted(relative, spec):
    if "include" in spec:
        return any(fnmatch.fnmatch(relative, p) for p in spec["include"])
    return relative.endswith(".md") and not any(fnmatch.fnmatch(relative, p) for p in spec.get("exclude", []))


# ---------- build ----------

def flatten(values, prefix=()):
    """Yield (path, value) for every leaf of nested Helm values."""
    for key, value in values.items():
        path = prefix + (str(key).replace(".", "\\."),)
        if isinstance(value, dict) and value:
            yield from flatten(value, path)
        else:
            yield ".".join(path), value


def check_values(name, recipe, settings):
    """Stop the build if a recipe sets something the chart doesn't have."""
    for option in [recipe, *recipe.get("options", {}).values()]:
        for path, _ in flatten(option.get("values", {})):
            parts = re.split(r"(?<!\\\\)\.", path)
            parents = [".".join(parts[:i]) for i in range(1, len(parts))]
            open_parent = any(p in recipe.get("open_settings", []) or
                              (p in settings and settings[p]["default"] == "{}") for p in parents)
            if path not in settings and not open_parent:
                raise SystemExit(f"{name}: a recipe sets {path!r}, which the chart doesn't have")


def collect(name, tool, recipe, cache):
    paths = needed_paths(tool, recipe)
    with ThreadPoolExecutor(6) as pool:
        found = pool.map(lambda item: Source(item[1]["repo"], item[1]["ref"], paths[item[0]], cache),
                         tool["sources"].items())
        sources = dict(zip(tool["sources"], found))

    def check_quote(item, what):
        source = sources[item["source"]]
        text = source.read(item["file"])
        if item["quote"] not in text:
            raise SystemExit(f"{name}: the quote for {what!r} is no longer in {source.url(item['file'])}")
        return source.url(item["file"], text[:text.index(item["quote"])].count("\n") + 1)

    chart_file = tool["chart_file"]
    chart = yaml.load(sources[chart_file["source"]].read(chart_file["file"]), Loader=Loader)
    kube = tool["kubernetes"]
    info = {
        "chart_ref": tool["chart"]["ref"], "namespace": tool["namespace"],
        "install": " ".join(["helm install", tool.get("release", name), tool["chart"]["ref"], "--version",
                             tool["chart"]["version"], "--namespace", tool["namespace"], "--create-namespace",
                             *tool.get("install_flags", [])]),
        "kubernetes": {"chart_requires": chart.get("kubeVersion"), "tested": kube["tested"],
                       "supported": kube.get("supported", kube["tested"]),
                       "source": check_quote(kube["evidence"], "Kubernetes versions")},
        "notes": [{"text": n["text"], "source": check_quote(n, n["text"])} for n in tool.get("notes", [])],
        "key_settings": tool.get("key_settings", []), "not_collected": tool.get("not_collected", []),
        "release": tool.get("release", name), "releases": tool.get("releases"), "chart_version": tool["chart"]["version"],
        "recipe": {**recipe,
                   "options": {k: {**o, "source": check_quote(o, o["title"])}
                               for k, o in recipe.get("options", {}).items()},
                   "first_use": [{**u, "source": check_quote(u, u["title"])} for u in recipe.get("first_use", [])]},
        "sources": {k: {"repo": s.repo, "ref": s.ref, "commit": s.commit} for k, s in sources.items()},
    }

    settings = {}
    for spec in tool["values"]:
        source = sources[spec["source"]]
        found = list(read_values(substitute(source.read(spec["file"]), spec.get("replace"))))
        for item in found:
            item["url"] = source.url(spec["file"], item.pop("line"))
        if spec.get("schema"):
            by_path = {item["path"]: item for item in found}
            for item in read_schema(json.loads(source.read(spec["schema"]))):
                known = by_path.get(item["path"])
                if known is None:
                    found.append({**item, "url": source.url(spec["schema"])})
                elif not known["description"]:
                    known["description"] = item["description"]
        for item in found:
            if spec.get("prefix"):
                item["path"] = f"{spec['prefix']}.{item['path']}"
            known = settings.setdefault(item["path"], item)
            known["description"] = known["description"] or item["description"]
    missing = [p for p in info["key_settings"] if p not in settings]
    if missing:
        raise SystemExit(f"{name}: key_settings not found in the chart: {missing}")
    check_values(name, recipe, settings)

    crds, fields = [], []
    for spec in tool["crds"]:
        source = sources[spec["source"]]
        for file in sorted(source.folder.glob(spec["glob"])):
            for doc in yaml.load_all(file.read_text(encoding="utf-8"), Loader=Loader):
                if not doc or doc.get("kind") != "CustomResourceDefinition":
                    continue
                s = doc["spec"]
                crds.append({"kind": s["names"]["kind"], "name": doc["metadata"]["name"], "group": s["group"],
                             "scope": s["scope"], "url": source.url(str(file.relative_to(source.folder))),
                             "versions": [{"name": v["name"], "served": v["served"], "storage": v["storage"],
                                           "deprecated": v.get("deprecated", False)} for v in s["versions"]]})
                for v in s["versions"]:
                    if v["storage"]:
                        for row in crd_fields(v["schema"]["openAPIV3Schema"]):
                            fields.append((s["names"]["kind"], doc["metadata"]["name"], v["name"], *row))

    docs = []
    for spec in tool["docs"]:
        source = sources[spec["source"]]
        root = source.folder / spec["root"]
        for file in sorted(p for p in root.rglob("*") if p.is_file()):
            relative = file.relative_to(root).as_posix()
            if not wanted(relative, spec):
                continue
            text = file.read_text(encoding="utf-8")
            site = site_address(spec["site_url"], relative) if "site_url" in spec else None
            if file.suffix == ".md":
                title, sections = split_markdown(text, relative)
            else:
                title, sections = relative, [("", text, 1)]
            for heading, body, line in sections:
                # Done after splitting, so line numbers still match the original file.
                body = substitute(inline_includes(body, spec, source), spec.get("replace"))
                docs.append((title, heading, body, source.url(f"{spec['root']}/{relative}", line), site))
    return info, list(settings.values()), crds, fields, docs


def build(args):
    config = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))["tools"]
    recipes = yaml.safe_load(Path(args.recipes).read_text(encoding="utf-8"))["tools"]
    names = args.tools or list(config)
    unknown = [n for n in names if n not in config]
    if unknown:
        raise SystemExit(f"Not in tools.yaml: {', '.join(unknown)}. Known tools: {', '.join(config)}")
    if not usable(args.db):
        Path(args.db).unlink(missing_ok=True)
        with sqlite3.connect(args.db) as db:
            db.executescript(SCHEMA)
            db.execute("INSERT INTO meta VALUES(?)", (FORMAT,))
        db.close()
    db = sqlite3.connect(args.db)
    for name in names:
        with db:  # one transaction per tool, so a failed build leaves the previous copy in place
            store(db, name, config[name], *collect(name, config[name], recipes.get(name, {}), Path(args.cache)))
    db.execute("VACUUM")
    db.close()


def usable(path):
    if not Path(path).exists():
        return False
    db = sqlite3.connect(path)
    try:
        return db.execute("SELECT format FROM meta").fetchone() == (FORMAT,)
    except sqlite3.DatabaseError:
        return False
    finally:
        db.close()


def split_name(path):
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])|[._-]", " ", path)


def store(db, name, tool, info, settings, crds, fields, docs):
    for table in ("settings", "crds", "crd_fields", "docs", "search"):
        db.execute(f"DELETE FROM {table} WHERE tool = ?", (name,))
    db.execute("INSERT OR REPLACE INTO tools VALUES(?,?,?,?,?,?,?)", (
        name, tool["title"], tool["purpose"], tool["version"], tool["chart"]["name"], tool["chart"]["version"],
        json.dumps(info, ensure_ascii=False)))
    db.executemany("INSERT INTO settings VALUES(?,?,?,?,?,?,?)", [
        (name, s["path"], s["type"], s["default"], s["description"], s["examples"], s["url"]) for s in settings])
    db.executemany("INSERT INTO crds VALUES(?,?,?,?,?,?,?)", [
        (name, c["kind"], c["name"], c["group"], c["scope"], json.dumps(c["versions"]), c["url"]) for c in crds])
    db.executemany("INSERT INTO crd_fields VALUES(?,?,?,?,?,?,?,?)", [(name, *f) for f in fields])
    db.executemany("INSERT INTO docs VALUES(?,?,?,?,?,?)", [(name, *d) for d in docs])
    crd_url = {c["name"]: c["url"] for c in crds}
    db.executemany("INSERT INTO search VALUES(?,?,?,?,?)", [
        *[(name, "setting", s["path"],
           # The split-up name lets "service monitor" find serviceMonitorSelector.
           f"{s['description']}\n{s['examples']}\n{s['default'] or ''}\n{split_name(s['path'])}", s["url"])
          for s in settings],
        *[(name, "field", f"{f[0]} {f[3]}", f[6], crd_url[f[1]]) for f in fields],
        *[(name, "doc", f"{d[0]} › {d[1]}" if d[1] and d[1] != d[0] else d[0], d[2], d[4] or d[3]) for d in docs]])
    print(f"{name} {tool['version']}: {len(docs)} doc sections, {len(settings)} Helm settings, "
          f"{len(crds)} CRDs, {len(fields)} CRD fields", file=sys.stderr)


# ---------- commands ----------

def connect(args):
    if not usable(args.db):
        raise SystemExit("Nothing collected yet. Run `python3 kubeyug_docs.py build` first.")
    db = sqlite3.connect(args.db)
    db.row_factory = sqlite3.Row
    return db


def tools(args):
    for t in connect(args).execute("SELECT * FROM tools"):
        info = json.loads(t["info"])
        print(f"{t['title']} {t['version']} - {t['purpose']}\n  {info['install']}\n")


def find(db, text, tool=None, what=None, limit=8, need_all=False):
    words = re.findall(r"\w+", text)
    words = [w for w in words if w.lower() not in STOP_WORDS] or words
    sql = ("SELECT tool, what, name, url, snippet(search, 3, '', '', ' … ', 24) AS text FROM search "
           "WHERE search MATCH ? AND (? IS NULL OR tool = ?) AND (? IS NULL OR what = ?) "
           # Name matches count for more. CRD fields are many and repetitive, so they rank lower.
           "ORDER BY bm25(search, 0, 0, 6.0, 1.0) * CASE what WHEN 'field' THEN 0.5 ELSE 1 END LIMIT ?")
    rows = []
    for joiner in (" AND ",) if need_all else (" AND ", " OR "):  # entries with every word come first
        query = joiner.join(f'"{w}"' for w in words)
        for r in db.execute(sql, (query, tool, tool, what, what, limit)) if words else []:
            if len(rows) < limit and tuple(r)[:4] not in {tuple(x)[:4] for x in rows}:
                rows.append(r)
    return rows


def search(args):
    rows = find(connect(args), " ".join(args.words), args.tool, args.what, args.limit)
    for r in rows:
        print(f"[{r['tool']}] {r['what']}: {r['name']}\n  {' '.join(r['text'].split())}\n  {r['url']}\n")
    if not rows:
        print("Nothing found.")


def setting(args):
    rows = connect(args).execute(
        "SELECT * FROM settings WHERE tool = ? AND (path = ? OR substr(path, 1, ?) = ?) ORDER BY rowid",
        (args.tool, args.path, len(args.path) + 1, args.path + ".")).fetchall()
    if not rows:
        raise SystemExit(f"No setting {args.path!r} for {args.tool}.")
    for i, r in enumerate(rows):
        default = "" if r["default_value"] is None else f" = {r['default_value']}"
        print(f"{r['path']} ({r['type']}){default}")
        if i == 0:
            for part in (r["description"], r["examples"] and "Example:\n" + r["examples"], r["url"]):
                if part:
                    print("  " + part.replace("\n", "\n  "))


def crd(args):
    db = connect(args)
    found = db.execute("SELECT * FROM crds WHERE lower(kind) = lower(?) OR name = ?", (args.kind, args.kind)).fetchall()
    if not found:
        raise SystemExit(f"No CRD {args.kind!r}.")
    for c in found:
        versions = ", ".join(v["name"] + ("" if v["served"] else " (not served)") + (" (stored)" if v["storage"] else "")
                             for v in json.loads(c["versions"]))
        print(f"{c['kind']} - {c['name']}, {c['scope']}, from {c['tool']}\n  versions: {versions}\n  {c['url']}")
        prefix = args.field or "spec"
        for f in db.execute("SELECT * FROM crd_fields WHERE tool = ? AND crd = ? AND (path = ? OR path LIKE ?) "
                            "ORDER BY rowid", (c["tool"], c["name"], prefix, prefix + ".%")):
            if f["path"].count(".") > prefix.count(".") + 1:
                continue
            print(f"  {f['path']} ({f['type']}{', required' if f['required'] else ''})")
            if f["description"]:
                print("      " + f["description"].split("\n")[0])


def meets(version, constraint):
    """Check a chart's kubeVersion such as '>=1.25.0-0'. Returns None if it has another form."""
    match = re.fullmatch(r">=\s*v?(\d+)\.(\d+)(\.\d+)?(-0)?", (constraint or "").strip())
    return version >= (int(match[1]), int(match[2])) if match else None


def verdict(version, kube):
    """Say whether a tool fits a Kubernetes version such as '1.37', going only by what its project publishes."""
    if meets(tuple(map(int, version.split("."))), kube["chart_requires"]) is False:
        return f"NO: the chart requires {kube['chart_requires']}"
    if version in kube["tested"]:
        return "yes: tested by the project"
    if version in kube["supported"]:
        return "supported, but not tested"
    if kube["tested"]:
        return f"UNKNOWN: tested only on {', '.join(kube['tested'])}"
    return f"UNKNOWN: no tested list published, chart requires {kube['chart_requires']}"


def minor_version(text):
    match = re.fullmatch(r"v?(\d+\.\d+)(\..*)?", text)
    if not match:
        raise SystemExit("Give a Kubernetes version such as 1.37.")
    return match[1]


def check(args):
    version = minor_version(args.version)
    for t in connect(args).execute("SELECT * FROM tools"):
        kube = json.loads(t["info"])["kubernetes"]
        print(f"{t['title']} {t['version']}: {verdict(version, kube)}\n  {kube['source']}")


def plan(args):
    import planner
    planner.run(args)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default=str(HERE / "kubeyug-docs.db"))
    parser.add_argument("--config", default=str(HERE / "tools.yaml"))
    parser.add_argument("--recipes", default=str(HERE / "recipes.yaml"))
    parser.add_argument("--cache", default=str(HERE / ".cache"))
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("plan")
    p.add_argument("request", nargs="+")
    p.add_argument("--kubernetes", help="the cluster's version, such as 1.37")
    p.add_argument("--answer", action="append", default=[], metavar="NAME=VALUE")
    p.add_argument("--out", help="also write the steps and files to this folder")
    p.add_argument("--offline", action="store_true", help="don't look for newer releases")
    p.set_defaults(run=plan)
    p = commands.add_parser("build")
    p.add_argument("tools", nargs="*")
    p.set_defaults(run=build)
    commands.add_parser("tools").set_defaults(run=tools)
    p = commands.add_parser("search")
    p.add_argument("words", nargs="+")
    p.add_argument("--tool")
    p.add_argument("--what", choices=["doc", "setting", "field"])
    p.add_argument("--limit", type=int, default=8)
    p.set_defaults(run=search)
    p = commands.add_parser("setting")
    p.add_argument("tool")
    p.add_argument("path")
    p.set_defaults(run=setting)
    p = commands.add_parser("crd")
    p.add_argument("kind")
    p.add_argument("field", nargs="?")
    p.set_defaults(run=crd)
    p = commands.add_parser("check")
    p.add_argument("version")
    p.set_defaults(run=check)
    args = parser.parse_args()
    args.run(args)


if __name__ == "__main__":
    try:
        main()
    except BrokenPipeError:
        sys.stderr.close()
