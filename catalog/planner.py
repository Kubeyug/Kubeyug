"""Turns a request such as "install Argo CD with high availability" into install steps.

The steps come only from recipes.yaml and the collected docs. Anything in the request that no recipe
covers is listed at the end with the closest official pages, and is never guessed.
"""
import argparse
import copy
import json
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml

import kubeyug_docs as catalog

NOT_INSTALL = r"\b(upgrad\w*|uninstall\w*|remove|delete|migrat\w*|roll ?back|troubleshoot\w*|debug)\b"
ALREADY = r"\b(already|existing|currently (?:have|run|use))\b"
ALREADY_AFTER = r"\b(?:is|are) (?:already|currently) (?:\w+)|\balready (?:installed|running|there)\b"
CLAUSE_END = r"[.;,](?=\s)|\b(?:but|where|which|that|with|on)\b"
NEGATED = r"\b(without|no|not|don'?t (?:need|want)|skip|except)\s+(?:\w+\s+){0,1}$"
FILLER = set("""install installing installation deploy deploying setup set up add get give want need needs like please would
 help us our we you your new cluster kubernetes k8s version use using run running make made configure configured enable
 enabled together along plus also so them they that this these those all it's its mode support tool tools stack latest
 have has already existing currently keep keeping behind through via at by into be as any some just namespace server
 without no not don dont t s size but domain email address reading reads installed five every each public role region store read secrets secret""".split()) | catalog.STOP_WORDS


# ---------- reading the request ----------

def phrase(words):
    return r"(?<![\w-])" + re.escape(words.lower()).replace(r"\ ", r"[\s-]+") + r"(?![\w-])"


def read_request(text, config, answers):
    """Work out the tools, options and answers in a request, and what is left over."""
    left = re.sub(r"\s+", " ", text.replace("’", "'"))
    result = {"install": [], "present": [], "options": {}, "declined": [], "answers": dict(answers), "kubernetes": None}

    match = re.search(r"\b(?:kubernetes|k8s|eks|gke|aks|cluster)\b(?: version| is| on| at| v)*\s*v?(1\.\d+)(?:\.\d+)?\b",
                      left, re.I)
    if match:
        result["kubernetes"] = match[1]
        left = left[:match.start()] + " " + left[match.end():]
    # Email before domain, because an email address contains a domain.
    for name in sorted(config["inputs"], key=lambda n: n != "email"):
        spec = config["inputs"][name]
        match = re.search(spec["pattern"], left, re.I)
        if match:
            result["answers"].setdefault(name, spec.get("format", "{}").format(match[1]))
            # Keep a word in place, so "50Gi" still selects the storage option.
            left = left[:match.start()] + f" <{name}> " + left[match.end():]

    left = clean = left.lower()

    # Longest phrases first, so "without grafana" wins over "grafana".
    found = []
    phrases = [(w, tool, None) for tool, r in config["tools"].items() for w in r["words"]]
    phrases += [(w, tool, key) for tool, r in config["tools"].items() for key, o in r["options"].items() for w in o["words"]]
    for words in sorted({p[0] for p in phrases}, key=len, reverse=True):
        for match in list(re.finditer(phrase(words), left)):
            for w, tool, key in phrases:
                if w == words:
                    found.append((match.start(), match.end(), tool, key))
            left = left[:match.start()] + "\0" * len(match[0]) + left[match.end():]  # keeps positions the same
    for start, end, tool, key in sorted(found, key=lambda f: f[0]):
        before, after = clean[:start], clean[end:]
        if re.search(NEGATED, before):
            result["declined"].append((tool, key))
        elif key is None:
            present = (re.search(ALREADY, re.split(r"[.;,]| but ", before)[-1])
                       or re.search(ALREADY_AFTER, re.split(CLAUSE_END, after)[0]))
            result["present" if present else "install"].append(tool)
        else:
            result["options"].setdefault(tool, set()).add(key)
    for tool, recipe in config["tools"].items():
        for key, option in recipe["options"].items():
            if any(name in result["answers"] for name in option.get("inputs", [])) and "domain" not in option["inputs"]:
                result["options"].setdefault(tool, set()).add(key)
    result["present"] = [t for t in dict.fromkeys(result["present"]) if t not in result["install"]]
    result["install"] = list(dict.fromkeys(result["install"]))
    left = re.sub(r"<\w+>|\0+", " ", left)
    result["left"] = [w for w in re.findall(r"[\w][\w.'-]*", left) if w.strip(".'-") not in FILLER]
    return result


def choose_options(want, config):
    """Return {tool: {option: why}} for the tools to install."""
    around, chosen = set(want["install"]) | set(want["present"]), {}
    for tool in want["install"]:
        chosen[tool] = {}
        for key, option in config["tools"][tool]["options"].items():
            together = option.get("with_all", [])
            helped_by = [t for t in option.get("with", []) if t in around] or (
                together if together and all(t in around for t in together) else [])
            if (tool, key) in want["declined"]:
                continue
            if key in want["options"].get(tool, ()):
                chosen[tool][key] = "you asked for it"
            elif helped_by:
                chosen[tool][key] = "because of " + " and ".join(helped_by)
    return chosen


def install_order(tools, config):
    order, left = [], list(tools)
    while left:
        ready = next((t for t in left if not any(a in left for a in config["tools"][t].get("after", []))), left[0])
        order.append(ready)
        left.remove(ready)
    return order


# ---------- values ----------

def merge(base, extra):
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            merge(base[key], value)
        else:
            base[key] = copy.deepcopy(value)
    return base


def fill(value, answers):
    if isinstance(value, dict):
        return {k: fill(v, answers) for k, v in value.items()}
    if isinstance(value, list):
        return [fill(v, answers) for v in value]
    if isinstance(value, str):
        return re.sub(r"\$\{(\w+)\}", lambda m: answers[m[1]], value)
    return value


# ---------- newer releases ----------

def newest_release(releases):
    """Return the newest stable chart version on GitHub, or None if it can't be reached."""
    try:
        out = subprocess.run(["git", "ls-remote", "--tags", "--refs", f"https://github.com/{releases['repo']}",
                              f"refs/tags/{releases['tag']}*"], capture_output=True, text=True, timeout=30, check=True)
    except (subprocess.SubprocessError, OSError):
        return None
    versions = re.findall(r"refs/tags/" + re.escape(releases["tag"]) + r"(\d+)\.(\d+)\.(\d+)$", out.stdout, re.M)
    return max((tuple(map(int, v)) for v in versions), default=None)


# ---------- the plan ----------

class Plan:
    def __init__(self):
        self.parts, self.files, self.number = [], {}, 0

    def add(self, text=""):
        self.parts.append(text)

    def step(self, title):
        self.number += 1
        self.add(f"### {self.number}. {title}\n")

    def run(self, *commands):
        self.add("```bash\n" + "\n".join(commands) + "\n```\n")

    def file(self, name, content):
        self.files[name] = content
        self.add(f"Save this as `{name}`:\n\n```yaml\n{content.rstrip()}\n```\n")


def applies(use, tool, chosen, around):
    options = chosen[tool]
    return (use.get("if_option") in (None, *options) and use.get("if_tool") in (None, *around)
            and not (use.get("unless_option") and use["unless_option"] in options)
            and not (use.get("unless_tool") and use["unless_tool"] in around))


def write_plan(text, want, chosen, order, tools, config, db, newer):
    plan, around = Plan(), set(order) | set(want["present"])
    uses = {t: [u for u in tools[t]["info"]["recipe"]["first_use"] if applies(u, t, chosen, around)] for t in order}
    asked = [name for t in order for item in [*(config["tools"][t]["options"][o] for o in chosen[t]), *uses[t]]
             for name in item.get("inputs", [])]
    unused = [v for n, v in want["answers"].items() if n not in asked]
    want["left"] = want["left"] + unused
    missing = [n for n in dict.fromkeys(asked) if n not in want["answers"]]
    answers = {**{n: config["inputs"][n]["placeholder"] for n in missing}, **want["answers"]}

    plan.add(f"# Install {', '.join(tools[t]['title'] for t in order)}\n")
    plan.add(f"Request: {text}\n")
    if missing:
        plan.add("**Replace these examples before you run anything**, or plan again with `--answer name=value`:\n")
        plan.add("\n".join(f"- `{n}`: {config['inputs'][n]['ask']}. Now `{answers[n]}`." for n in missing) + "\n")
    if want["left"]:
        plan.add(f"**Not covered by these steps:** {', '.join(want['left'])}. See the end.\n")

    plan.add("## Check first\n")
    plan.step("Check your Kubernetes version")
    version = want["kubernetes"]
    if not version:
        plan.run("kubectl version")
    plan.add(f"| Tool | {'Fits Kubernetes ' + version if version else 'Tested on Kubernetes'} |\n| --- | --- |\n" + "\n".join(
        f"| [{tools[t]['title']} {tools[t]['version']}]({k['source']}) | "
        + (catalog.verdict(version, k) if version else
           ", ".join(k["tested"]) or f"not published, chart requires {k['chart_requires']}") + " |"
        for t in order for k in [tools[t]["info"]["kubernetes"]]) + "\n")
    blocked = [tools[t]["title"] for t in order
               if version and catalog.verdict(version, tools[t]["info"]["kubernetes"]).startswith("NO")]
    if blocked:
        plan.add(f"**Stop here.** {', '.join(blocked)} will not install on Kubernetes {version}.\n")

    plan.step("Look for clashes")
    groups = sorted({r["api_group"] for t in order for r in
                     db.execute("SELECT DISTINCT api_group FROM crds WHERE tool = ?", (t,))})
    plan.run("helm list --all-namespaces",
             "kubectl get crd -o name | grep -E '(" + "|".join(re.escape(g) for g in groups) + ")$'")
    plan.add("If the second command prints anything, that tool or its CRDs are already there. Find out who manages "
             "them before you continue.\n")
    needs = {}
    for t in order:
        for o in chosen[t]:
            api = config["tools"][t]["options"][o].get("needs_api")
            if api and api not in groups:
                needs.setdefault(api, []).append(tools[t]["title"])
    for api, users in needs.items():
        plan.run(f"kubectl api-resources --api-group={api}")
        plan.add(f"This one must list something: {', '.join(dict.fromkeys(users))} needs the `{api}` API.\n")

    for t in order:
        info, recipe = tools[t]["info"], config["tools"][t]
        ref, namespace, release = info["chart_ref"], info["namespace"], info["release"]
        plan.add(f"## {tools[t]['title']}\n")
        if newer.get(t):
            plan.add(f"Chart {newer[t]} is out. These steps use {info['chart_version']}, the version whose docs were checked.\n")
        values = fill(copy.deepcopy(recipe.get("values", {})), answers)
        for o in chosen[t]:
            merge(values, fill(recipe["options"][o]["values"], answers))
        flags = ""
        if values:
            plan.step(f"Write the settings for {tools[t]['title']}")
            for o, why in chosen[t].items():
                option = info["recipe"]["options"][o]
                note = " " + option["note"] if option.get("note") else ""
                plan.add(f"- {option['title']} ({why}). [Source]({option['source']}).{note}")
            plan.add()
            name = f"{t}-values.yaml"
            plan.file(name, yaml.safe_dump(values, sort_keys=False, allow_unicode=True))
            flags = f" \\\n  --values {name}"
        command = (f"helm install {release} {ref} \\\n  --version {info['chart_version']} "
                   f"--namespace {namespace} --create-namespace{flags}")
        plan.step(f"Install {tools[t]['title']}")
        if recipe.get("trial") == "client":
            plan.add("Do a trial run first. It changes nothing. It checks the chart and settings but not your cluster, "
                     "because this chart uses CRDs that only exist after the install:\n")
        else:
            plan.add("Do a trial run first. It checks the result against your cluster and changes nothing:\n")
        plan.run(command + f" \\\n  --dry-run={recipe.get('trial', 'server')} > /dev/null && echo OK")
        plan.add("If it prints `OK`, install:\n")
        plan.run(command + " \\\n  --wait --timeout 10m")
        plan.add("Then check it:\n")
        plan.run(*recipe["check"])
        for use in uses[t]:
            plan.step(fill(use["title"], answers))
            if use.get("manifest"):
                plan.file(use["manifest"], fill(use["content"], answers))
            commands = ([f"kubectl apply -f {use['manifest']}"] if use.get("manifest") else []) + use.get("run", [])
            if commands:
                plan.run(*commands)
            plan.add(f"{fill(use['text'], answers)} [Source]({use['source']}).\n")

    plan.add("## Good to know\n")
    plan.add("\n".join(f"- **{tools[t]['title']}:** {n['text']} [Source]({n['source']})."
                       for t in order for n in tools[t]["info"]["notes"]) + "\n")
    if want["left"]:
        plan.add("## Not covered\n")
        plan.add(f"No tested steps exist yet for: {', '.join(want['left'])}. The closest official pages and settings:\n")
        rows = [r for t in order for r in catalog.find(db, " ".join(want["left"]), t, limit=3)]
        plan.add("\n".join(f"- {tools[r['tool']]['title']}: [{r['name']}]({r['url']})" for r in rows) or "- Nothing found.")
        plan.add()
    return plan


def run(args):
    config = yaml.safe_load(Path(args.recipes).read_text(encoding="utf-8"))
    text = " ".join(args.request)
    answers = {}
    for item in args.answer:
        name, _, value = item.partition("=")
        if name not in config["inputs"] or not value:
            raise SystemExit(f"--answer takes NAME=VALUE. Known names: {', '.join(config['inputs'])}")
        answers[name] = value
    if re.search(NOT_INSTALL, text.lower()):
        raise SystemExit("Only installs are supported so far, not upgrades, removals or troubleshooting. "
                         "Try `search` for the official pages.")
    want = read_request(text, config, answers)
    if args.kubernetes:
        want["kubernetes"] = catalog.minor_version(args.kubernetes)
    want["install"] = [t for t in want["install"] if (t, None) not in want["declined"]]
    if not want["install"]:
        raise SystemExit(f"No tool to install in that request. Known tools: {', '.join(config['tools'])}")

    # Fetch only the tools this request needs, straight from their official sources.
    known = {t["name"] for t in catalog.connect(args).execute("SELECT name FROM tools")} if catalog.usable(args.db) else set()
    if set(want["install"]) - known:
        catalog.build(argparse.Namespace(**{**vars(args), "tools": [t for t in want["install"] if t not in known]}))
    db = catalog.connect(args)
    tools = {r["name"]: {**dict(r), "info": json.loads(r["info"])} for r in db.execute("SELECT * FROM tools")}

    order = install_order(want["install"], config)
    chosen = choose_options(want, config)
    newer = {}
    if not args.offline:
        with ThreadPoolExecutor(5) as pool:
            for t, latest in zip(order, pool.map(lambda t: newest_release(tools[t]["info"]["releases"]), order)):
                current = tuple(map(int, tools[t]["info"]["chart_version"].lstrip("v").split(".")))
                if latest and latest > current:
                    newer[t] = ".".join(map(str, latest))
    plan = write_plan(text, want, chosen, order, tools, config, db, newer)
    steps = "\n".join(plan.parts)
    print(steps)
    if args.out:
        folder = Path(args.out)
        folder.mkdir(parents=True, exist_ok=True)
        for name, content in {**plan.files, "steps.md": steps}.items():
            (folder / name).write_text(content, encoding="utf-8")
