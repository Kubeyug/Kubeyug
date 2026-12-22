# Docs catalog

Collects the official docs, Helm chart settings and CRDs of Kubernetes tools into one searchable database. Every
entry links to its source, and every source is pinned to an exact version.

Covered so far: cert-manager, Argo CD, Prometheus (kube-prometheus-stack), Envoy Gateway and External Secrets.

## Use it

Needs Python 3.9+, git and about 1 GB of disk space, mostly for `.cache`, which you can delete after a build.

```bash
cd catalog
pip install -r requirements.txt
python3 kubeyug_docs.py build        # downloads the sources from GitHub and writes kubeyug-docs.db

python3 kubeyug_docs.py search persistent storage for prometheus
python3 kubeyug_docs.py search vault kubernetes auth --tool external-secrets
python3 kubeyug_docs.py setting cert-manager crds
python3 kubeyug_docs.py crd ExternalSecret spec.target
python3 kubeyug_docs.py check 1.37   # which tools are tested on this Kubernetes version
```

`check` says `UNKNOWN` when a project publishes nothing about a version. It never guesses.

## Add a tool or a version

Edit `tools.yaml` and build again. Compatibility claims and notes each carry a `quote` that must appear word for word
in the source file. If the source changes, the build fails and names the claim to review.

## Limits

- Only one version of each tool is collected at a time.
- CRD fields are collected six levels deep, for the stored version of each CRD.
- Some optional subcharts are not collected. See `not_collected` in `tools.yaml`.

The database contains text from the projects' own documentation, which is under the Apache 2.0 licence.
