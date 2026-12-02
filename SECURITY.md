# Security policy

## Reporting a vulnerability

Please do not open a public issue. Use GitHub's
[private vulnerability reporting](https://github.com/informatikerVonBreuf/photo-ai-platform/security/advisories/new)
with a description, the affected version or commit and reproduction steps.
You should receive an acknowledgement within 7 days.

## Scope and design assumptions

- The stack is designed for a single trusted host: every port is bound to
  `127.0.0.1` and data services live on a private Docker network.
- No image, prompt or vector leaves the machine unless a cloud role is
  explicitly enabled (`CLOUD_PROVIDERS_ALLOWED=true` plus a provider per
  role). Provider hosts are allowlisted at startup.
- Secrets live only in `.env` (never committed). Only the container that
  needs a provider key receives it.
- Images sent to a provider are re-encoded from pixels: EXIF and GPS
  metadata are removed.

See [docs/gouvernance-donnees-ia.md](docs/gouvernance-donnees-ia.md) for the
data governance rules.
