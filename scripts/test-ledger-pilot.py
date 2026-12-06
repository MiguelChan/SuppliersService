#!/usr/bin/env python3
"""Verify the packaged three-service ledger pilot against disposable PostgreSQL."""
import argparse
import base64
from contextlib import ExitStack, contextmanager
import http.cookiejar
import importlib
import json
import os
from pathlib import Path
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import uuid

import grpc
from grpc_tools import protoc
import psycopg

ROOT = Path(__file__).resolve().parents[1]
OPERATION = "suppliers.create"
METHOD = "/finance.suppliers.v1.SuppliersService/CreateSupplier"
DOMAIN = "finance.test"
PASSWORD = "fixture-only"
POLICY = "finance/authorization/v1/application_policy.proto"
LEDGER = "finance/accounts/v1/ledger_supplier_access.proto"
SUPPLIER = "finance/suppliers/v1/suppliers.proto"


def run(*args):
    return subprocess.run(args, check=True, text=True, capture_output=True, timeout=30).stdout.strip()


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Fixture:
    def __init__(self, stack, directory, auth_root, accounts_root):
        self.stack = stack
        self.directory = directory
        self.auth_root = auth_root
        self.accounts_root = accounts_root
        self.logs = []
        self.secrets = [PASSWORD]
        self.ca = directory / "ca.crt"
        self.ca_key = directory / "ca.key"

    def connect(self, db):
        return psycopg.connect(host="127.0.0.1", port=self.db_port, dbname=db,
                              user="probe", password=PASSWORD, autocommit=True, connect_timeout=3)

    def query(self, db, sql, parameters=None):
        with self.connect(db) as connection:
            result = connection.execute(sql, parameters)
            return result.fetchone() if result.description else None

    def setup_database(self):
        name = "supplier-ledger-" + uuid.uuid4().hex[:12]
        container = run("docker", "run", "-d", "--rm", "--name", name, "-p", "127.0.0.1::5432",
                        "-e", "POSTGRES_USER=probe", "-e", f"POSTGRES_PASSWORD={PASSWORD}",
                        "-e", "POSTGRES_DB=auth_probe", "postgres:16-alpine")

        def cleanup():
            run("docker", "stop", "--time", "5", container)
            for _ in range(20):
                if not run("docker", "ps", "-aq", "--filter", f"name=^/{name}$"):
                    return
                time.sleep(0.2)
            raise RuntimeError("PostgreSQL fixture container remained after cleanup")

        self.stack.callback(cleanup)
        for _ in range(40):
            result = subprocess.run(("docker", "exec", container, "pg_isready", "-h", "127.0.0.1",
                                     "-U", "probe", "-d", "auth_probe"), timeout=5, capture_output=True)
            if result.returncode == 0:
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("PostgreSQL fixture did not start")
        self.db_port = run("docker", "port", container, "5432/tcp").split(":")[-1]
        self.query("auth_probe", "CREATE DATABASE accounts_probe")
        self.query("auth_probe", "CREATE DATABASE suppliers_probe")
        for database, schema, repo in (
            ("auth_probe", "auth_db", self.auth_root / "authorization-service"),
            ("accounts_probe", "accountsdb", self.accounts_root / "accounts-service"),
            ("suppliers_probe", "suppliersdb", ROOT),
        ):
            self.query(database, f"CREATE SCHEMA {schema}")
            versions = (repo / "src/main/resources/db/migration").glob("V*.sql")
            for version in sorted(versions, key=lambda path: int(path.name.split("__")[0][1:])):
                self.query(database, version.read_text())
        self.query("accounts_probe", "INSERT INTO accountsdb.ledgers VALUES ('A', true), ('B', true)")

    def setup_ca(self):
        run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(self.ca_key),
            "-out", str(self.ca), "-days", "1", "-subj", "/CN=Disposable supplier ledger test CA",
            "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign")
        self.ca_key.chmod(0o600)
        self.ssl_context = ssl.create_default_context(cafile=str(self.ca))

    def cert(self, name, peer=None):
        crt, key, csr, ext = (self.directory / f"{name}.{suffix}" for suffix in ("crt", "key", "csr", "ext"))
        run("openssl", "req", "-new", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key),
            "-out", str(csr), "-subj", f"/CN={name}")
        san = f"URI:spiffe://{DOMAIN}/{peer}" if peer else "DNS:localhost"
        usage = "clientAuth" if peer else "serverAuth"
        ext.write_text(f"authorityKeyIdentifier=keyid,issuer\nsubjectKeyIdentifier=hash\nbasicConstraints=CA:FALSE\n"
                       f"keyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage={usage}\nsubjectAltName={san}\n")
        run("openssl", "x509", "-req", "-in", str(csr), "-CA", str(self.ca), "-CAkey", str(self.ca_key),
            "-CAcreateserial", "-out", str(crt), "-days", "1", "-extfile", str(ext))
        key.chmod(0o600)
        return crt, key

    def properties(self, label, values):
        config = self.directory / f"{label}.properties"
        config.write_text("".join(f"{key}={value}\n" for key, value in values.items()))
        config.chmod(0o600)
        return config

    def start(self, label, command):
        path = self.directory / f"{label}.log"
        self.logs.append(path)
        log = self.stack.enter_context(path.open("w"))
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        self.stack.callback(self.stop, process)
        return process

    def boot(self, label, jar, db, values):
        common = {
            "spring.profiles.active": "dev", "server.address": "127.0.0.1",
            "spring.datasource.url": f"jdbc:postgresql://127.0.0.1:{self.db_port}/{db}",
            "spring.datasource.username": "probe", "spring.datasource.password": PASSWORD,
            "spring.datasource.hikari.maximum-pool-size": 4, "app.grpc.enabled": "true",
            "app.grpc.ca": self.ca, "app.grpc.trust-domain": DOMAIN,
        }
        config = self.properties(label, common | values)
        return self.start(label, [str(Path(os.environ["JAVA_HOME"]) / "bin/java"), "-XX:ActiveProcessorCount=2",
                                  "-Xmx256m", "-jar", str(jar), f"--spring.config.additional-location=file:{config}"])

    @staticmethod
    def stop(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

    def wait_http(self, url, process):
        last_error = "health check returned false"
        for _ in range(100):
            if process.poll() is not None:
                raise RuntimeError("Packaged service exited before readiness")
            try:
                with urllib.request.urlopen(url, context=self.ssl_context, timeout=1) as response:
                    if json.load(response)["healthy"]:
                        return
            except (OSError, ValueError) as error:
                last_error = str(error)
                time.sleep(0.2)
        raise RuntimeError("Service readiness timed out: " + last_error)

    def request(self, path, method="GET", body=None, credentials=None, form=False, opener=None, headers=None):
        headers = dict(headers or {})
        headers["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
        if credentials:
            headers["Authorization"] = "Basic " + base64.b64encode(":".join(credentials).encode()).decode()
            self.secrets.append(headers["Authorization"])
        data = None if body is None else (urllib.parse.urlencode(body) if form else json.dumps(body)).encode()
        request = urllib.request.Request(self.issuer + path, data, headers, method=method)
        response = (opener.open(request, timeout=10) if opener
                    else urllib.request.urlopen(request, context=self.ssl_context, timeout=10))
        with response:
            raw = response.read()
            return json.loads(raw) if raw else None

    def sign_up(self, name):
        user = f"{name}@example.com", "Aa1!Fixture" + uuid.uuid4().hex[:8]
        self.secrets.append(user[1])
        opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=self.ssl_context),
                                             urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        csrf = self.request("/api/csrf", opener=opener)
        self.request("/api/sign-up", "POST", {"firstName": "Pilot", "lastName": "Owner",
            "emailAddress": user[0], "phoneNumber": "1234567890", "password": user[1]},
            opener=opener, headers={csrf["headerName"]: csrf["token"]})
        subject = self.query("auth_probe", "SELECT profile_id FROM auth_db.profiles WHERE email_address = %s", (user[0],))[0]
        return user, subject

    def register(self, label, owner):
        app = self.request("/api/applications", "POST", {"application": {"appName": label,
            "shortDescription": "Disposable integration fixture", "redirectUrl": "https://example.com"}}, owner)
        self.secrets.append(app["clientSecret"])
        return app

    def endpoint(self, target, path, action, owner):
        return self.request(f"/api/applications/{target['applicationId']}/endpoints", "POST",
                            {"httpMethod": "POST", "path": path, "action": action}, owner)["endpointId"]

    def channel(self, target_port, pair):
        cert, key = pair
        credentials = grpc.ssl_channel_credentials(self.ca.read_bytes(), key.read_bytes(), cert.read_bytes())
        return self.stack.enter_context(grpc.secure_channel(f"localhost:{target_port}", credentials,
                                         options=(("grpc.enable_retries", 0),)))

    def supplier_counts(self, expected):
        actual = self.query("suppliers_probe", """
            SELECT count(*) FILTER (WHERE ledger_id='A'), count(*) FILTER (WHERE ledger_id='B')
            FROM suppliersdb.ledger_suppliers
        """)
        assert actual == expected, actual
        assert self.query("suppliers_probe", "SELECT count(*) FROM suppliersdb.suppliers") == (0,)
        print(f"PostgreSQL suppliers: A={actual[0]}, B={actual[1]}", flush=True)

    def report_logs(self):
        for path in self.logs:
            output = path.read_text()[-8000:]
            for secret in self.secrets:
                output = output.replace(secret, "[REDACTED]")
            print(f"{path.name}: {output}", file=sys.stderr, flush=True)


def generated_stubs(directory, auth_root, accounts_root):
    destination = directory / "generated"
    destination.mkdir()
    supplier = ROOT / "suppliers-grpc-contract/src/main/proto"
    auth = auth_root / "authorization-grpc-contract/src/main/proto"
    accounts = accounts_root / "accounts-grpc-contract/src/main/proto"
    assert (supplier / POLICY).read_bytes() == (auth / POLICY).read_bytes() == (accounts / POLICY).read_bytes()
    assert (supplier / LEDGER).read_bytes() == (accounts / LEDGER).read_bytes()
    status = protoc.main(["protoc", f"-I{supplier}", f"--python_out={destination}",
                          f"--grpc_python_out={destination}", str(supplier / LEDGER), str(supplier / SUPPLIER)])
    assert status == 0, "Protobuf generation failed"
    sys.path.insert(0, str(destination))
    return tuple(importlib.import_module(name) for name in (
        "finance.accounts.v1.ledger_supplier_access_pb2",
        "finance.accounts.v1.ledger_supplier_access_pb2_grpc",
        "finance.suppliers.v1.suppliers_pb2",
        "finance.suppliers.v1.suppliers_pb2_grpc",
    ))


def expect(label, code, action):
    try:
        action()
    except grpc.RpcError as error:
        assert error.code() == code, f"{label}: expected {code.name}, got {error.code().name}"
    else:
        raise AssertionError(f"{label}: unexpectedly succeeded")
    print(f"PASS {label}: {code.name}", flush=True)


def test(fixture, contracts):
    accounts, accounts_rpc, suppliers, suppliers_rpc = contracts
    fixture.setup_database()
    fixture.setup_ca()
    auth_http, auth_grpc, acct_http, acct_grpc, sup_grpc = [port() for _ in range(5)]
    auth_server = fixture.cert("authorization")
    accounts_server = fixture.cert("accounts")
    suppliers_server = fixture.cert("suppliers")
    fixture.issuer = issuer = f"https://localhost:{auth_http}"
    auth_jar = fixture.auth_root / "authorization-service/build/libs/authorization-service-0.0.1-SNAPSHOT.jar"
    auth_values = {"server.port": auth_http, "server.ssl.certificate": f"file:{auth_server[0]}",
        "server.ssl.certificate-private-key": f"file:{auth_server[1]}", "app.grpc.port": auth_grpc,
        "app.grpc.cert": auth_server[0], "app.grpc.key": auth_server[1], "app.oauth.issuer": issuer,
        "app.pepper.value": "owned-fixture", "app.bcrypt.iterations": 11, "app.retention.enabled": "false"}
    bootstrap = fixture.boot("bootstrap", auth_jar, "auth_probe", auth_values)
    fixture.wait_http(issuer + "/api/deep_ping", bootstrap)
    owner, subject_a = fixture.sign_up("owner-a")
    _, subject_b = fixture.sign_up("owner-b")
    for book, subject in (("A", subject_a), ("B", subject_b)):
        fixture.query("accounts_probe", "INSERT INTO accountsdb.ledger_owners VALUES (%s,%s,%s)", (book, issuer, subject))

    consumer = fixture.register("Pilot consumer", owner)
    account = fixture.register("Accounts pilot", owner)
    supplier = fixture.register("Suppliers pilot", owner)
    assert fixture.query("auth_probe", "SELECT count(*) FROM auth_db.applications WHERE app_name = 'Pilot consumer'") == (1,)
    endpoint = fixture.endpoint(supplier, METHOD, OPERATION, owner)
    accounts_endpoint = fixture.endpoint(account, "/finance.accounts.v1.AccountsAccessService/GetCaller", "accounts.caller.read", owner)
    fixture.request(f"/api/applications/{supplier['applicationId']}/grants", "POST",
        {"sourceApplicationId": consumer["applicationId"], "endpointId": endpoint}, owner)
    fixture.stop(bootstrap)
    authorization = fixture.boot("authorization", auth_jar, "auth_probe", auth_values | {
        "app.grpc.ledger-policy.enabled": "true", "app.grpc.ledger-policy.accounts-client": account["clientId"],
        "app.grpc.ledger-policy.suppliers-client": supplier["clientId"]})
    fixture.wait_http(issuer + "/api/deep_ping", authorization)
    accounts_peer = fixture.cert("accounts-peer", "client/" + account["clientId"])
    supplier_peer = fixture.cert("suppliers-peer", "client/" + supplier["clientId"])
    consumer_peer = fixture.cert("consumer", "client/" + consumer["clientId"])
    admin_a = fixture.cert("owner-a", "ledger-owner/" + subject_a)
    admin_b = fixture.cert("owner-b", "ledger-owner/" + subject_b)
    accounts_process = fixture.boot("accounts", fixture.accounts_root / "accounts-service/build/libs/accounts-service-1.0.0.jar",
        "accounts_probe", {"server.port": acct_http, "app.grpc.port": acct_grpc,
            "app.grpc.cert": accounts_server[0], "app.grpc.key": accounts_server[1], "app.grpc.auth-host": "localhost",
            "app.grpc.auth-port": auth_grpc, "app.grpc.auth-cert": accounts_peer[0], "app.grpc.auth-key": accounts_peer[1],
            "app.grpc.auth-client-id": account["clientId"], "app.grpc.auth-client-secret": account["clientSecret"],
            "app.grpc.endpoint-id": accounts_endpoint, "app.grpc.issuer": issuer,
            "app.grpc.ledger-pilot.suppliers-client": supplier["clientId"]})
    fixture.wait_http(f"http://localhost:{acct_http}/api/deep_ping", accounts_process)

    supplier_props = fixture.properties("suppliers", {"server.host": "127.0.0.1", "server.port": sup_grpc,
        "tls.domain": DOMAIN, "tls.ca": fixture.ca, "tls.server-cert": suppliers_server[0], "tls.server-key": suppliers_server[1],
        "tls.client-cert": supplier_peer[0], "tls.client-key": supplier_peer[1], "authorization.host": "localhost",
        "authorization.port": auth_grpc, "accounts.host": "localhost", "accounts.port": acct_grpc,
        "oauth.issuer": issuer, "oauth.client-id": supplier["clientId"], "oauth.client-secret": supplier["clientSecret"],
        "db.url": f"jdbc:postgresql://127.0.0.1:{fixture.db_port}/suppliers_probe", "db.user": "probe", "db.password": PASSWORD})
    fixture.start("suppliers", [str(ROOT / "suppliers-grpc-contract/build/install/suppliers-grpc/bin/suppliers-grpc"), str(supplier_props)])
    token = fixture.request("/oauth/token", "POST", {"grant_type": "client_credentials", "audience": supplier["clientId"]},
                            (consumer["clientId"], consumer["clientSecret"]), form=True)["access_token"]
    fixture.secrets.append(token)
    consumer_channel = fixture.channel(sup_grpc, consumer_peer)
    grpc.channel_ready_future(consumer_channel).result(timeout=15)
    owner_a = accounts_rpc.LedgerSupplierAccessServiceStub(fixture.channel(acct_grpc, admin_a))
    owner_b = accounts_rpc.LedgerSupplierAccessServiceStub(fixture.channel(acct_grpc, admin_b))
    create_rpc = suppliers_rpc.SuppliersServiceStub(consumer_channel).CreateSupplier

    def create(book, key, bearer=token):
        request = suppliers.CreateSupplierRequest(ledger_id=book, display_name="Pilot supplier", request_id=key)
        return create_rpc(request, metadata=(("authorization", "Bearer " + bearer),), timeout=9)

    def update(owner_stub, effect, key, enabled=True):
        owner_stub.SetLedgerApplicationPolicy(accounts.SetLedgerApplicationPolicyRequest(
            ledger_id="A", application=accounts.LedgerApplicationRef(issuer=issuer, subject=str(consumer["applicationId"])),
            operation_id=OPERATION, effect=effect, enabled=enabled, request_id=key), timeout=5)

    allow = accounts.LEDGER_APPLICATION_POLICY_EFFECT_ALLOW
    block = accounts.LEDGER_APPLICATION_POLICY_EFFECT_DENY
    denied = grpc.StatusCode.PERMISSION_DENIED
    expect("published operation grants zero access", denied, lambda: create("A", "before-allow"))
    fixture.supplier_counts((0, 0))
    expect("owner B cannot grant on A", denied, lambda: update(owner_b, allow, "foreign-allow"))
    assert fixture.query("auth_probe", "SELECT count(*) FROM auth_db.ledger_application_policy_changes") == (0,)
    update(owner_a, allow, "allow-A")
    created = create("A", "create-A")
    assert created.ledger_id == "A" and created.supplier_id
    assert create("A", "create-A") == created
    print("PASS owner granted A, supplier created once and replayed", flush=True)
    fixture.supplier_counts((1, 0))
    expect("same token denied for B", denied, lambda: create("B", "create-B"))
    fixture.query("accounts_probe", "UPDATE accountsdb.ledgers SET supplier_creation_allowed=false WHERE ledger_id='A'")
    expect("ledger eligibility vetoes an ALLOW", denied, lambda: create("A", "disabled-A"))
    fixture.query("accounts_probe", "UPDATE accountsdb.ledgers SET supplier_creation_allowed=true WHERE ledger_id='A'")
    update(owner_a, block, "deny-A")
    assert fixture.query("auth_probe", """
        SELECT count(*) FROM auth_db.ledger_application_policy WHERE ledger_id='A' AND enabled
    """) == (2,)
    assert fixture.query("auth_probe", """
        SELECT count(*) FROM auth_db.ledger_application_policy_changes WHERE ledger_id='A' AND actor_subject=%s
    """, (subject_a,)) == (2,)
    expect("same token denied for A after confirmed block", denied, lambda: create("A", "after-block"))
    expect("block also denies an earlier successful key", denied, lambda: create("A", "create-A"))
    expect("invalid token rejected", grpc.StatusCode.UNAUTHENTICATED, lambda: create("A", "invalid", "x" * 43))
    update(owner_a, block, "unblock-A", enabled=False)
    fixture.stop(accounts_process)
    expect("AccountsService outage prevents writing", grpc.StatusCode.UNAVAILABLE, lambda: create("A", "accounts-out"))
    fixture.stop(authorization)
    expect("AuthorizationService outage prevents writing", grpc.StatusCode.UNAVAILABLE, lambda: create("A", "auth-out"))
    fixture.supplier_counts((1, 0))
    assert all(secret not in path.read_text() for path in fixture.logs for secret in fixture.secrets)


@contextmanager
def interrupts():
    def interrupt(_signal, _frame):
        raise KeyboardInterrupt()
    previous = signal.signal(signal.SIGTERM, interrupt)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--authorization-root", required=True, type=Path)
    parser.add_argument("--accounts-root", required=True, type=Path)
    args = parser.parse_args()
    with interrupts(), tempfile.TemporaryDirectory(prefix="supplier-ledger-") as directory, ExitStack() as stack:
        fixture = Fixture(stack, Path(directory), args.authorization_root.resolve(), args.accounts_root.resolve())
        try:
            test(fixture, generated_stubs(fixture.directory, fixture.auth_root, fixture.accounts_root))
        except BaseException:
            fixture.report_logs()
            raise
    print("PASS packaged three-service pilot and cleanup", flush=True)


if __name__ == "__main__":
    main()
