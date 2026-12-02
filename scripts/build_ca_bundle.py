"""Build infra/certs/ca-bundle.pem for containers behind a TLS-inspecting proxy.

Antivirus "HTTPS scanning" (Avast, Kaspersky, ...) or a corporate proxy
re-signs outbound TLS with its own root certificate. Windows trusts it, the
Linux containers do not, so calls to the opt-in cloud provider fail with
CERTIFICATE_VERIFY_FAILED. This script concatenates the public Mozilla bundle
(certifi) with the local root(s) exported as PEM into infra/certs/, e.g.:

    powershell scripts/export_local_root_ca.ps1 "Avast Web/Mail Shield Root"
    python scripts/build_ca_bundle.py

Then set EXTRA_CA_BUNDLE=/certs/ca-bundle.pem in .env. Only the api and
enricher containers mount infra/certs; the bundle contains public
certificates only, never private keys.
"""

from __future__ import annotations

from pathlib import Path

import certifi


CERTS_DIR = Path(__file__).resolve().parents[1] / "infra" / "certs"
OUTPUT = CERTS_DIR / "ca-bundle.pem"


def main() -> None:
    extra = sorted(
        path for path in CERTS_DIR.glob("*.pem") if path.name != OUTPUT.name
    )
    if not extra:
        raise SystemExit(f"No extra root certificate (*.pem) found in {CERTS_DIR}")
    parts = [Path(certifi.where()).read_text(encoding="ascii")]
    for path in extra:
        text = path.read_text(encoding="ascii").strip()
        if "PRIVATE KEY" in text or "BEGIN CERTIFICATE" not in text:
            raise SystemExit(f"{path.name} is not a public PEM certificate")
        parts.append(f"# Local root: {path.name}\n{text}\n")
    OUTPUT.write_text("\n".join(parts), encoding="ascii", newline="\n")
    print(f"Wrote {OUTPUT} ({len(extra)} extra root(s))")


if __name__ == "__main__":
    main()
