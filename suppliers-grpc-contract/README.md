# Suppliers gRPC contract

The [v1 schema](src/main/proto/finance/suppliers/v1/suppliers.proto) defines
`/finance.suppliers.v1.SuppliersService/CreateSupplier`. SuppliersService
publishes it as `suppliers.create` for the `ledger` resource type.

The receiving service checks the consumer's token, operation and ledger ID with
[AuthorizationService](https://github.com/MiguelChan/AuthorizationService/pull/63).
After an explicit allow, it checks whether the same ledger admits supplier
creation with AccountsService. It persists the supplier and idempotency result in
one local transaction scoped to the ledger. The existing HTTP API uses its
legacy storage and must have no access to pilot records.

This source schema can generate Java messages and stubs using `protoc` and
`protoc-gen-grpc-java`. The legacy Gradle build continues to build the HTTP
service. Build integration and the gRPC handler belong to the implementation
delivery.
