# Intranet documents (Node)

The same service as `../intranet_docs_py`, in Node, against the same intranet.

- **Tools:** `whoami` and `get_document(name)`.
- **Auth:** a per-user static credential, scheme `bearer`: each employee stores an API token under Connected Integrations and `context.credential.value` is that token. (An OAuth service would read `context.oauthToken` instead; a bearer token is used here because it needs no identity provider to test.)
- **Allowlist:** `intranet.example.com:8443`; change it and `BASE_URL` in `service.mjs` together.
- **Use `https://`** (the example does); a bearer token over plain HTTP is readable on the wire. CollHive's end-to-end test rewrites the scheme to `http://` only because its throwaway test server has no certificate. Redirects are refused (`redirect: "error"`), so the token can never follow one to another host.
- **Packages:** none (Node 18+'s `fetch`).
- **Errors:** 401 raises `CredentialRejected`, 404 raises `ToolError`; any other status, a network failure and an answer that is not JSON are `ToolError`s.

A test fixture of CollHive's own, run end to end by `backend/tests/integration/test_service_e2e_docker.py`.
