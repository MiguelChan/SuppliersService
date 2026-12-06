# Ledger-scoped supplier creation

This module packages the gRPC supplier service separately from the legacy HTTP
application. [CreateSupplier](src/main/proto/finance/suppliers/v1/suppliers.proto)
uses the gRPC method `/finance.suppliers.v1.SuppliersService/CreateSupplier`
and registers it as `suppliers.create` on a ledger resource on startup. Provision
the matching OAuth endpoint and application credentials before starting it.

The gRPC service uses mTLS and a recipient-bound OAuth application token.
AuthorizationService evaluates the exact ledger and operation on every call.
AccountsService checks the ledger's eligibility before the supplier write.
The resulting application identity, ledger, and request key identify the
idempotency record. Both services are checked again before a replay. The gRPC
process uses `suppliersdb.ledger_suppliers` and the HTTP process uses its existing
tables. Apply migration V4 before starting this module.

The executable takes a properties file. Supply `server.host`, `server.port`,
`tls.domain`, `tls.ca`, `tls.server-cert`, `tls.server-key`,
`tls.client-cert`, `tls.client-key`, `authorization.host`, `authorization.port`,
`accounts.host`, `accounts.port`, `oauth.issuer`, `oauth.client-id`,
`oauth.client-secret`, `db.url`, `db.user`, and `db.password`. Keep real secrets
in the deployment's secret store and restrict the runtime database user to the
ledger supplier table. The listener only accepts CA-authenticated peers with a URI
SAN of the form `spiffe://<trust-domain>/client/<oauth-client-id>`.

## Run the integrated pilot

From the SuppliersService checkout, with JDK 25, Python 3.12, Docker, and OpenSSL
available, pass checkouts containing the companion AuthorizationService and
AccountsService runtime changes:

```sh
bash scripts/run-ledger-pilot.sh /path/to/AuthorizationService /path/to/AccountsService
```

The script starts all three packaged services and a disposable PostgreSQL
container on loopback. It verifies the canonical contract copies, and checks
that the same application token can create in A, cannot create in B, and is
denied in A after the owner confirms a block. SQL proves that A gets one
supplier and B gets none. CI runs the same command against pinned revisions.
