# Security policy

## Reporting a vulnerability

Please report suspected vulnerabilities **privately** via GitHub's
[private vulnerability reporting](https://github.com/House-Operator/FrigateLPRManagement.v2/security/advisories/new)
(Security tab → *Report a vulnerability*). Do not open a public issue.

This application can open a physical garage door, so reports touching
authentication, sessions, passkeys, the ingest pipeline or the release/CI
supply chain are treated as high priority. Expect an acknowledgement within a
few days.

## Supported versions

Only the latest release receives security fixes.

## Hardening notes for operators

- Put the app behind TLS and ideally an identity-aware proxy (Cloudflare Access,
  Tailscale, …); it controls a physical door.
- Privileged roles (operator/admin) need a **passkey** session by default
  (`REQUIRE_PASSKEY_FOR_PRIVILEGED`); password-only sessions are read-only.
- Set `FORWARDED_ALLOW_IPS` to your gateway/proxy so rate limits see real client IPs.
- `/metrics` is disabled unless `METRICS_TOKEN` is set; `/api/docs` is disabled in prod.
- Releases are cut automatically from merged PR titles (`auto-release.yml`), but each one still needs
  approval in the `release` environment, and they carry signed build
  provenance: `gh attestation verify oci://ghcr.io/house-operator/frigate-lpr@<digest> --repo House-Operator/FrigateLPRManagement.v2`.
- Plate and snapshot data is personal data; keep the DB and snapshot volume on
  encrypted storage and tune `RETENTION_DAYS`.
