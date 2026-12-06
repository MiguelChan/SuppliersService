package com.finance.suppliers;

import com.finance.accounts.v1.CheckLedgerSupplierCreationRequest;
import com.finance.accounts.v1.LedgerSupplierAccessServiceGrpc.LedgerSupplierAccessServiceBlockingStub;
import com.finance.authorization.v1.AccessDecision;
import com.finance.authorization.v1.ApplicationPolicyServiceGrpc.ApplicationPolicyServiceBlockingStub;
import com.finance.authorization.v1.ApplicationRef;
import com.finance.authorization.v1.EvaluateApplicationAccessRequest;
import com.finance.authorization.v1.ResourceRef;
import com.finance.authorization.v1.ResourceType;
import com.finance.suppliers.v1.CreateSupplierRequest;
import com.finance.suppliers.v1.CreateSupplierResponse;
import com.finance.suppliers.v1.SuppliersServiceGrpc;
import io.grpc.Context;
import io.grpc.Metadata;
import io.grpc.Status;
import io.grpc.StatusRuntimeException;
import io.grpc.stub.StreamObserver;
import java.sql.PreparedStatement;
import java.sql.SQLException;
import java.util.ArrayList;
import java.util.UUID;
import java.util.concurrent.TimeUnit;
import javax.sql.DataSource;

final class SupplierCreation extends SuppliersServiceGrpc.SuppliersServiceImplBase {
    static final Context.Key<String> PEER = Context.key("supplier-consumer");
    static final Context.Key<String> BEARER = Context.key("supplier-bearer");
    static final Metadata.Key<String> AUTHORIZATION = Metadata.Key.of("authorization", Metadata.ASCII_STRING_MARSHALLER);
    private final DataSource database;
    private final ApplicationPolicyServiceBlockingStub authorization;
    private final LedgerSupplierAccessServiceBlockingStub accounts;
    private final String issuer;

    SupplierCreation(DataSource database, ApplicationPolicyServiceBlockingStub authorization,
        LedgerSupplierAccessServiceBlockingStub accounts, String issuer) {
        this.database = database;
        this.authorization = authorization;
        this.accounts = accounts;
        this.issuer = issuer;
    }

    @Override
    public void createSupplier(CreateSupplierRequest request, StreamObserver<CreateSupplierResponse> observer) {
        try {
            String token = BEARER.get();
            if (token == null) {
                throw Status.UNAUTHENTICATED.asRuntimeException();
            }
            if (Context.current().getDeadline() == null || !valid(request.getLedgerId())
                || !valid(request.getRequestId()) || !valid(request.getDisplayName())) {
                throw Status.INVALID_ARGUMENT.asRuntimeException();
            }
            var access = authorization.withDeadlineAfter(3, TimeUnit.SECONDS).evaluateApplicationAccess(
                EvaluateApplicationAccessRequest.newBuilder().setAccessToken(token).setOperationId(SupplierServer.OPERATION)
                    .setResource(ResourceRef.newBuilder().setId(request.getLedgerId()).setType(ResourceType.RESOURCE_TYPE_LEDGER)).build());
            if (access.getDecision() != AccessDecision.ACCESS_DECISION_ALLOW) {
                throw Status.PERMISSION_DENIED.asRuntimeException();
            }
            if (!issuer.equals(access.getApplication().getIssuer()) || !valid(access.getApplication().getSubject())
                || !access.getClientId().equals(PEER.get())) {
                throw Status.UNAUTHENTICATED.asRuntimeException();
            }
            var eligibility = accounts.withDeadlineAfter(3, TimeUnit.SECONDS).checkLedgerSupplierCreation(
                CheckLedgerSupplierCreationRequest.newBuilder().setLedgerId(request.getLedgerId()).build());
            if (!eligibility.getAllowed()) {
                throw Status.PERMISSION_DENIED.asRuntimeException();
            }
            if (Context.current().isCancelled()) {
                throw Status.CANCELLED.asRuntimeException();
            }
            observer.onNext(persist(request, access.getApplication()));
            observer.onCompleted();
        } catch (StatusRuntimeException e) {
            observer.onError(e.getStatus().getCode().toStatus().asRuntimeException());
        } catch (SQLException e) {
            observer.onError(Status.UNAVAILABLE.asRuntimeException());
        }
    }

    static String bearer(Metadata metadata) {
        var headers = metadata.getAll(AUTHORIZATION);
        if (headers == null) {
            return null;
        }
        var values = new ArrayList<String>();
        headers.forEach(values::add);
        if (values.size() != 1 || !values.getFirst().matches("(?i:Bearer) [A-Za-z0-9_-]{43}")) {
            return null;
        }
        return values.getFirst().substring(7);
    }

    private CreateSupplierResponse persist(CreateSupplierRequest request, ApplicationRef application) throws SQLException {
        try (var connection = database.getConnection()) {
            connection.setAutoCommit(false);
            try (var insert = connection.prepareStatement("""
                    INSERT INTO suppliersdb.ledger_suppliers(issuer, subject, ledger_id, request_id, display_name, supplier_id)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT (issuer, subject, ledger_id, request_id) DO NOTHING
                    """);
                 var find = connection.prepareStatement("""
                    SELECT supplier_id, display_name FROM suppliersdb.ledger_suppliers
                    WHERE issuer = ? AND subject = ? AND ledger_id = ? AND request_id = ?
                    """)) {
                bind(insert, application, request);
                insert.setString(5, request.getDisplayName());
                insert.setObject(6, UUID.randomUUID());
                insert.executeUpdate();
                bind(find, application, request);
                try (var result = find.executeQuery()) {
                    if (!result.next()) {
                        throw new SQLException("Supplier creation result missing");
                    }
                    if (!result.getString("display_name").equals(request.getDisplayName())) {
                        throw Status.ALREADY_EXISTS.asRuntimeException();
                    }
                    var response = CreateSupplierResponse.newBuilder().setLedgerId(request.getLedgerId())
                        .setSupplierId(result.getObject("supplier_id", UUID.class).toString()).build();
                    connection.commit();
                    return response;
                }
            } catch (RuntimeException | SQLException e) {
                connection.rollback();
                throw e;
            }
        }
    }

    private static void bind(PreparedStatement statement, ApplicationRef app, CreateSupplierRequest request) throws SQLException {
        statement.setString(1, app.getIssuer());
        statement.setString(2, app.getSubject());
        statement.setString(3, request.getLedgerId());
        statement.setString(4, request.getRequestId());
    }

    private static boolean valid(String value) {
        return !value.isBlank() && value.length() <= 255 && value.indexOf(0) == -1;
    }
}
