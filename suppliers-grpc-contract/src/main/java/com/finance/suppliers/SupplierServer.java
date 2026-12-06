package com.finance.suppliers;

import com.finance.accounts.v1.LedgerSupplierAccessServiceGrpc;
import com.finance.authorization.v1.ApplicationPolicyServiceGrpc;
import com.finance.authorization.v1.Operation;
import com.finance.authorization.v1.PublishOperationRequest;
import com.finance.authorization.v1.ResourceType;
import com.zaxxer.hikari.HikariConfig;
import com.zaxxer.hikari.HikariDataSource;
import io.grpc.Grpc;
import io.grpc.ManagedChannel;
import io.grpc.Metadata;
import io.grpc.Server;
import io.grpc.ServerCall;
import io.grpc.ServerCallHandler;
import io.grpc.ServerInterceptor;
import io.grpc.ServerInterceptors;
import io.grpc.Status;
import io.grpc.netty.shaded.io.grpc.netty.GrpcSslContexts;
import io.grpc.netty.shaded.io.grpc.netty.NettyChannelBuilder;
import io.grpc.netty.shaded.io.grpc.netty.NettyServerBuilder;
import io.grpc.netty.shaded.io.netty.handler.ssl.ClientAuth;
import io.grpc.stub.MetadataUtils;
import java.io.File;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.cert.X509Certificate;
import java.util.Base64;
import java.util.List;
import java.util.Properties;
import java.util.concurrent.TimeUnit;

public final class SupplierServer {
    static final String OPERATION = "suppliers.create";
    static final String METHOD = "/finance.suppliers.v1.SuppliersService/CreateSupplier";
    private final Properties config;
    private final File ca;

    private SupplierServer(Properties config) {
        this.config = config;
        ca = file("tls.ca");
    }

    public static void main(String[] args) throws Exception {
        if (args.length != 1) {
            throw new IllegalArgumentException("Supply the path to the service properties file");
        }
        Properties config = new Properties();
        try (var reader = Files.newBufferedReader(Path.of(args[0]))) {
            config.load(reader);
        }
        new SupplierServer(config).run();
    }

    private void run() throws Exception {
        try (var pool = new HikariDataSource(database())) {
            ManagedChannel authorization = channel("authorization");
            ManagedChannel accounts = null;
            Server server = null;
            Thread shutdown = null;
            try {
                accounts = channel("accounts");
                var authorizationStub = ApplicationPolicyServiceGrpc.newBlockingStub(authorization)
                    .withInterceptors(MetadataUtils.newAttachHeadersInterceptor(credentials()));
                var accountsStub = LedgerSupplierAccessServiceGrpc.newBlockingStub(accounts);
                authorizationStub.withDeadlineAfter(5, TimeUnit.SECONDS).publishOperation(PublishOperationRequest.newBuilder()
                    .setOperation(Operation.newBuilder().setId(OPERATION).setFullRpcMethod(METHOD)
                        .setResourceType(ResourceType.RESOURCE_TYPE_LEDGER)).build());
                var service = new SupplierCreation(pool, authorizationStub, accountsStub, required("oauth.issuer"));
                server = NettyServerBuilder.forAddress(new InetSocketAddress(required("server.host"), port("server")))
                    .sslContext(GrpcSslContexts.forServer(file("tls.server-cert"), file("tls.server-key"))
                        .trustManager(ca).clientAuth(ClientAuth.REQUIRE).build())
                    .maxInboundMessageSize(8192).maxInboundMetadataSize(4096).maxConcurrentCallsPerConnection(32)
                    .addService(ServerInterceptors.intercept(service, peerAuthentication(required("tls.domain")))).build();
                Server running = server.start();
                shutdown = new Thread(() -> {
                    running.shutdownNow();
                    await(running);
                });
                Runtime.getRuntime().addShutdownHook(shutdown);
                running.awaitTermination();
            } finally {
                if (server != null) {
                    server.shutdownNow();
                    await(server);
                }
                authorization.shutdownNow();
                if (accounts != null) {
                    accounts.shutdownNow();
                    accounts.awaitTermination(5, TimeUnit.SECONDS);
                }
                authorization.awaitTermination(5, TimeUnit.SECONDS);
                if (shutdown != null) {
                    try {
                        Runtime.getRuntime().removeShutdownHook(shutdown);
                    } catch (IllegalStateException ignored) {
                        // JVM shutdown already started.
                    }
                }
            }
        }
    }

    private HikariConfig database() {
        HikariConfig pool = new HikariConfig();
        pool.setJdbcUrl(required("db.url"));
        pool.setUsername(required("db.user"));
        pool.setPassword(required("db.password"));
        pool.setMaximumPoolSize(4);
        pool.setConnectionTimeout(2500);
        pool.addDataSourceProperty("socketTimeout", "4");
        pool.addDataSourceProperty("options", "-c statement_timeout=2500 -c lock_timeout=2000");
        return pool;
    }

    private ManagedChannel channel(String name) throws Exception {
        return NettyChannelBuilder.forAddress(required(name + ".host"), port(name))
            .sslContext(GrpcSslContexts.forClient().trustManager(ca)
                .keyManager(file("tls.client-cert"), file("tls.client-key")).build())
            .disableRetry().maxInboundMessageSize(8192).build();
    }

    private Metadata credentials() {
        String client = required("oauth.client-id");
        String secret = required("oauth.client-secret");
        if (!client.matches("[A-Za-z0-9_-]{1,64}") || !secret.matches("[A-Za-z0-9_-]{43}")) {
            throw new IllegalArgumentException("Invalid operational OAuth credentials");
        }
        Metadata metadata = new Metadata();
        String value = Base64.getEncoder().encodeToString((client + ":" + secret).getBytes(StandardCharsets.UTF_8));
        metadata.put(SupplierCreation.AUTHORIZATION, "Basic " + value);
        return metadata;
    }

    private static ServerInterceptor peerAuthentication(String domain) {
        if (!domain.matches("[a-z0-9.-]+")) {
            throw new IllegalArgumentException("Invalid gRPC trust domain");
        }
        return new ServerInterceptor() {
            @Override
            public <Q, S> ServerCall.Listener<Q> interceptCall(ServerCall<Q, S> call, Metadata metadata, ServerCallHandler<Q, S> next) {
                try {
                    var session = call.getAttributes().get(Grpc.TRANSPORT_ATTR_SSL_SESSION);
                    if (session == null) {
                        throw Status.UNAUTHENTICATED.asRuntimeException();
                    }
                    var cert = (X509Certificate) session.getPeerCertificates()[0];
                    var names = cert.getSubjectAlternativeNames();
                    String prefix = "spiffe://" + domain + "/client/";
                    String peer = null;
                    if (names != null) {
                        for (List<?> name : names) {
                            if (Integer.valueOf(6).equals(name.getFirst()) && name.get(1).toString().startsWith(prefix)) {
                                String candidate = name.get(1).toString().substring(prefix.length());
                                if (peer != null || !candidate.matches("[A-Za-z0-9_-]{1,64}")) {
                                    throw Status.UNAUTHENTICATED.asRuntimeException();
                                }
                                peer = candidate;
                            }
                        }
                    }
                    String bearer = SupplierCreation.bearer(metadata);
                    if (peer != null && bearer != null) {
                        var context = io.grpc.Context.current()
                            .withValues(SupplierCreation.PEER, peer, SupplierCreation.BEARER, bearer);
                        return io.grpc.Contexts.interceptCall(context, call, metadata, next);
                    }
                } catch (Exception ignored) {
                    // Only one matching URI SAN can establish the caller.
                }
                call.close(Status.UNAUTHENTICATED, new Metadata());
                return new ServerCall.Listener<>() { };
            }
        };
    }

    private String required(String key) {
        String value = config.getProperty(key);
        if (value == null || value.isBlank()) {
            throw new IllegalArgumentException("Missing configuration: " + key);
        }
        return value;
    }

    private File file(String key) {
        return new File(required(key));
    }

    private int port(String name) {
        return Integer.parseInt(required(name + ".port"));
    }

    private static void await(Server server) {
        try {
            server.awaitTermination(5, TimeUnit.SECONDS);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        }
    }
}
