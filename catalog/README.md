# Docs catalog

Collects the official docs, Helm chart settings and CRDs of Kubernetes tools into one searchable database. Every
entry links to its source, and every source is pinned to an exact version.

Covered so far: cert-manager, Argo CD, Prometheus (kube-prometheus-stack), Envoy Gateway and External Secrets.

## Get install steps

Needs Python 3.9+, git and about 400 MB of disk space.

```bash
cd catalog
pip install -r requirements.txt
python3 kubeyug_docs.py plan "Install Argo CD with high availability on Kubernetes 1.37"
python3 kubeyug_docs.py plan "Install Prometheus, Envoy Gateway, cert-manager and Argo CD for argocd.mycompany.com" --out steps
```

`plan` downloads the official sources of just the tools in the request the first time, then prints numbered steps: check
the cluster, write the settings, do a trial run, install, check it and use it. With `--out` it also writes `steps.md`
and the settings files to a folder. It never touches your cluster itself. You run the commands.

- Several tools in one request are put in a working order and connected to each other.
- It asks for what it doesn't know, such as an email address. Give answers in the request or with `--answer email=...`.
- Anything it has no tested steps for is listed at the end with the closest official pages. It doesn't guess.
- It uses no AI model, so it costs nothing to run. Requests are matched against the phrases in `recipes.yaml`.

The steps need Helm 3.13 or later.

## Look things up

```bash
python3 kubeyug_docs.py build        # collect all five tools at once
python3 kubeyug_docs.py search persistent storage for prometheus
python3 kubeyug_docs.py search vault kubernetes auth --tool external-secrets
python3 kubeyug_docs.py setting cert-manager crds
python3 kubeyug_docs.py crd ExternalSecret spec.target
python3 kubeyug_docs.py check 1.37   # which tools are tested on this Kubernetes version
```

`check` says `UNKNOWN` when a project publishes nothing about a version. It never guesses.

## Add a tool or a version

Edit `tools.yaml` for the sources and `recipes.yaml` for the steps, then build again. Compatibility claims and notes each carry a `quote` that must appear word for word
in the source file. If the source changes, the build fails and names the claim to review.

## Limits

- `plan` covers installs only, not upgrades or removals.
- Only one version of each tool is collected at a time.
- CRD fields are collected six levels deep, for the stored version of each CRD.
- Some optional subcharts are not collected. See `not_collected` in `tools.yaml`.

The database contains text from the projects' own documentation, which is under the Apache 2.0 licence.
