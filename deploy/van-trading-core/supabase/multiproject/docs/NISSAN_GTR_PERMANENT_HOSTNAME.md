# Nissan GTR permanent API hostname — planned, not active

Owner selected public API origin: https://api.nissangtrauto.co.zw

Read-only DNS and host observations on 2026-12-02:
- Authoritative nameservers: ns1–ns4.impressivehost.com. The apex A record points to Vercel (76.76.21.21). Authoritative A, AAAA and CNAME for the new API name return NXDOMAIN. Preserve all existing website, mail, verification and CAA records. No DNS record has been changed.
- Existing Caddy 2.11.4 is active and listens on TCP 80/443. Current Caddyfile adaptation could not be completed; the full active configuration and lifecycle integration need independent verification before reload.
- Existing loopback listeners occupy 18080 and 18081; 18081 belongs to tunnel-client. Do not stop, replace or reassign them. Candidate port 18083 was observed free (not a reservation). Recheck immediately before admitted install.
- Domain CAA permits letsencrypt.org. The separately named .planned Caddyfile is a source-only candidate, adapted successfully using the target's actual Caddy executable. It has never been imported or activated.
- The manifest preserves the original project UUID, slug, gtr_prod database and PLANNED status. Existing sample/rehearsal manifests remain unchanged.

## Recommended DNS path

Retain ImpressiveHost authoritative DNS and existing Caddy rather than require a paid partial Cloudflare DNS plan or migrate the entire live zone. This choice requires verifying an externally reachable, stable OCI public ingress address for van-trading-core, and the existing Caddy service configuration. Add only an A record named api pointing to that independently verified address, TTL 300 if supported. Do not use a private interface, Tailscale IP, unverified egress IP or Vercel apex IP. Leave the apex and all mail and verification records alone. If the existing public ingress is unsuitable, evaluate a separately approved full Cloudflare DNS migration after complete authoritative-zone export, DNSSEC and mail verification; do not assume a CNAME to a tunnel UUID works for a non-Cloudflare zone.

## Acceptance (not performed)

1. Obtain authorized DNS management access and verify the stable public ingress address; confirm public HTTPS and ACME reachability, with no exposure of PostgreSQL or internal service ports.
2. Reconcile existing service configuration and reserve the planned loopback port; obtain the original release disposition and new scope-bound admission.
3. Qualify the final gateway, JWT issuer, public URL, callback ingress, project key binding and shared-service isolation for the exact planned manifest.
4. Integrate the separately reviewed Caddy block through the existing lifecycle, preserving all other sites; test certificate, hostname routing, Realtime, provider contracts and negative cross-project access before production client cutover.
5. Update every app's exact approved release configuration and verify actual live transactions. Keep rollback evidence. Do not use this document or the PLANNED status as release authority.

No production database, DNS, Caddy configuration, credentials, ports or routes were modified by this source-only preparation.
