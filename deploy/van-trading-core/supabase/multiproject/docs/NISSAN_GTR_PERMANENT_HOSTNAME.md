# Nissan GTR permanent API hostname — planned, not active

Owner selected public API origin: https://api.nissangtrauto.co.zw

## Observed state, 2026-12-02

- ImpressiveHost remains authoritative (ns1–ns4.impressivehost.com). The owner created the API A record at 84.12.76.70, TTL 300. Independent authoritative and recursive DNS readback succeeded on oracle-admin (receipt ff49cd8c663b2d61a736aae9). Apex remains 76.76.21.21 and www remains the Vercel CNAME. DNS alone does not establish HTTPS or production release admission.
- Existing Caddy 2.11.4 is active on TCP 80/443. Existing loopback listeners on 18080/18081 must remain undisturbed; 18081 is tunnel-client. Candidate loopback port 18083 was observed free (not a reservation).
- The initially failed Caddy adapter invocation lacked the running service's public VAN_PUBLIC_HOST variable, causing its first site block to be interpreted as global options. Supplying only the validated public hostname yielded a successful offline adaptation of both the existing file and the combined candidate.
- The full combined adaptation preserved both original routes and all other adapted fields, modulo a bijection of two automatically generated route-group labels. The only additional route matches api.nissangtrauto.co.zw and proxies to 127.0.0.1:18083. No reload, new certificate, or live route was activated. The source file and Caddy PID remained unchanged.
- Offline qualification used planned snippet source from VAN commit b1b413a2d3cb432f6f2b0fbc1930e63658d5ee10. Target Caddyfile SHA256: 7fce642d342f385c0c28db84d576dbd6fe4e60a5e1e10f7839471e5b9915ef26. Combined temporary configuration SHA256: 8a2bba7c7c08ed3403dfa3aca054a86d674cda8372898e87a589212030e0e7ed.
- Native offline receipt 1e21a75417ff93f97f68e941; private report /var/lib/dial-gtr-migration/gtr-caddy-integration-saweknxu/result.json, SHA256 45d46eab8d31e2c354275d85b8ccb52c56286d736e34807b50accf53941a5e96. This qualifies the observed on-disk configuration's adaptation. Subsequent read-only GET of the existing local Caddy admin configuration proved exact JSON equality with the adapted baseline, with one HTTP server in both. Receipt fe8f456a223b816309b6337d; active canonical JSON SHA256 4827b89a5638c60f8587c2dcea992b530e73b8bfc560c7e43e41b9443487e770. No config values were returned, no reload or proposed route activation was performed, and successful future lifecycle/TLS acceptance remains separate.
- Public-IP reservation remains unverified: OCI CLI instance-principal GetPublicIpByIpAddress returned 404 NotAuthorizedOrNotFound on oracle-admin (receipt b447af21ee0ff71af1f52792). No reservation or tenancy configuration was changed. Resolve through authorized OCI ownership, not by replaying a denied action.
- Project UUID, slug, gtr_prod database and PLANNED status remain unchanged. Existing sample/rehearsal manifests remain unchanged.

## Ingress decision

Retain ImpressiveHost authoritative DNS and existing Caddy. Preserve existing website, mail, verification, CAA and other records. The owner-created DNS entry is already present; do not recreate or replace it without need. A stable OCI public ingress allocation, successful lifecycle validation, and independently admitted exact production release are still required. Do not expose PostgreSQL or internal service ports. Domain CAA allows Let's Encrypt.

## Remaining acceptance (not performed)

1. Verify stable public ingress allocation through authorized OCI ownership, confirm public HTTPS and ACME reachability, and recheck storage capacity and the exact available loopback port immediately before any admitted install.
2. Obtain the original release disposition and exact scope-bound admission. Confirm the currently served Caddy runtime, lifecycle and rollback plan against the observed source and refreshed candidate.
3. Qualify the final gateway, project-specific JWT issuer, public URL, callback ingress, project key binding and shared-service isolation for the exact planned manifest.
4. Integrate the separately reviewed Caddy block through the existing lifecycle only after admission; preserve all other sites, and verify certificate, hostname routing, Realtime, provider contracts and negative cross-project access before production client cutover.
5. Update every app's exact approved release configuration, build signed release artifacts and verify actual live transactions and physical devices. Keep rollback evidence.

No production database, Caddy configuration, credentials, listeners or routes were modified by this source-only qualification. Owner DNS creation is separately recorded above. PLANNED is not release authority.
