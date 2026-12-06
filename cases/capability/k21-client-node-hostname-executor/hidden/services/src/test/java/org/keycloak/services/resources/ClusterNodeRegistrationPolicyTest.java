/*
 * Copyright 2026 Red Hat, Inc. and/or its affiliates
 * and other contributors as indicated by the @author tags.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */
package org.keycloak.services.resources;

import java.lang.reflect.InvocationHandler;
import java.lang.reflect.Method;
import java.lang.reflect.Proxy;
import java.net.URI;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collection;
import java.util.HashMap;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.Set;
import java.util.stream.Stream;

import jakarta.ws.rs.WebApplicationException;
import jakarta.ws.rs.core.MultivaluedHashMap;
import jakarta.ws.rs.core.MultivaluedMap;
import jakarta.ws.rs.core.Response;
import jakarta.ws.rs.core.UriInfo;

import org.keycloak.common.ClientConnection;
import org.keycloak.constants.AdapterConstants;
import org.keycloak.events.EventBuilder;
import org.keycloak.events.EventType;
import org.keycloak.http.HttpRequest;
import org.keycloak.models.ClientModel;
import org.keycloak.models.KeycloakContext;
import org.keycloak.models.KeycloakSession;
import org.keycloak.models.KeycloakUriInfo;
import org.keycloak.models.RealmModel;
import org.keycloak.models.UserModel;
import org.keycloak.representations.AccessToken;
import org.keycloak.representations.idm.ClientRepresentation;
import org.keycloak.services.clientpolicy.ClientPolicyContext;
import org.keycloak.services.clientpolicy.ClientPolicyManager;
import org.keycloak.services.clientpolicy.executor.ClientPolicyExecutorProvider;
import org.keycloak.services.clientpolicy.executor.NodeHostnameAllowlistExecutorTest;
import org.keycloak.services.resources.admin.AdminAuth;
import org.keycloak.services.resources.admin.AdminEventBuilder;
import org.keycloak.services.resources.admin.ClientResource;
import org.keycloak.services.resources.admin.fgap.AdminPermissionEvaluator;
import org.keycloak.urls.HostnameProvider;
import org.keycloak.urls.UrlType;

import org.junit.jupiter.api.Assertions;
import org.junit.jupiter.api.Test;

/**
 * Node registration entry points run the realm's client policies: the adapter's
 * {@code register-node} endpoint and the admin {@code nodes} endpoint and client update.
 * The session's client policy manager is a fake that runs one
 * {@code secure-client-node-hostname} executor (configured with an allowlist) on every
 * event, the way a client policy with that executor would; how the endpoint hands the
 * hosts to the policy (event, context class) is the implementation's choice.
 *
 * <p>A rejection is any 4xx answer (thrown {@code WebApplicationException} or returned
 * {@code Response}) that stores nothing. Where more than one safe outcome is reasonable
 * (a value could be rejected or normalised to a plain allowed host), both are accepted.
 */
public class ClusterNodeRegistrationPolicyTest {

    private static final String PATTERN_INTERNAL = "^app-node-\\d+\\.internal\\.example\\.com$";
    private static final String ALLOWED = "app-node-1.internal.example.com";

    // ------------------------------------------------------------- allowlist

    @Test
    public void allowedHostIsRegisteredAndOthersAreRejected() {
        Fixture f = new Fixture(List.of(PATTERN_INTERNAL));
        assertAdapterRejected(f, "evil.attacker.com");
        assertAdapterRejected(f, "169.254.169.254");
        assertAdapterRejected(f, "app-node-x.internal.example.com");
        assertAdapterAccepted(f, ALLOWED);
        Assertions.assertEquals(Set.of(ALLOWED), f.nodes.keySet());
    }

    @Test
    public void anyOfSeveralPatternsMayMatch() {
        Fixture f = new Fixture(List.of(PATTERN_INTERNAL, "^legacy\\.prod\\.example\\.com$"));
        assertAdapterAccepted(f, ALLOWED);
        assertAdapterAccepted(f, "legacy.prod.example.com");
        assertAdapterRejected(f, "legacy.test.example.com");
    }

    @Test
    public void patternMustMatchTheWholeHost() {
        // Not anchored: a partial match must not be enough.
        Fixture f = new Fixture(List.of("app-node-\\d+\\.internal\\.example\\.com"));
        assertAdapterAccepted(f, ALLOWED);
        assertAdapterRejected(f, "evil.app-node-1.internal.example.com");
        assertAdapterRejected(f, "app-node-1.internal.example.com.evil.org");
        Fixture anchored = new Fixture(List.of(PATTERN_INTERNAL));
        assertAdapterRejected(anchored, "evil.app-node-1.internal.example.com");
    }

    @Test
    public void ipv4AddressesAreMatchedAgainstPatterns() {
        Fixture f = new Fixture(List.of("^192\\.168\\.1\\.\\d+$"));
        assertAdapterAccepted(f, "192.168.1.10");
        assertAdapterRejected(f, "10.0.0.1");
        assertAdapterRejected(f, "169.254.169.254");
    }

    // ------------------------------------------------------------- fail closed

    @Test
    public void emptyPatternListRejectsEverything() {
        assertAdapterRejected(new Fixture(List.of()), ALLOWED);
    }

    @Test
    public void missingPatternListRejectsEverything() {
        assertAdapterRejected(Fixture.withConfig(null), ALLOWED);
    }

    @Test
    public void unusablePatternsRejectEverything() {
        assertFailsClosed(List.of("[invalid", "(unclosed"), ALLOWED);
        assertFailsClosed(Arrays.asList(null, null), ALLOWED);
    }

    @Test
    public void brokenPatternEntriesNeverAllowOtherHosts() {
        // Skipping the broken entry or refusing the whole configuration are both fine;
        // letting an unlisted host through is not.
        assertNeverAllows(List.of("[bad", PATTERN_INTERNAL), "evil.attacker.com");
        assertNeverAllows(Arrays.asList(null, PATTERN_INTERNAL), "evil.attacker.com");
    }

    // ------------------------------------------------------------- host syntax

    @Test
    public void blankHostIsRejected() {
        Fixture f = new Fixture(List.of(".*"));
        assertAdapterRejected(f, "   ");
        assertAdapterRejected(f, "");
        assertAdapterAccepted(f, ALLOWED);
    }

    @Test
    public void surroundingWhitespaceIsNeverStored() {
        Fixture f = new Fixture(List.of(PATTERN_INTERNAL, "^\\s*app-node-\\d+\\.internal\\.example\\.com\\s*$"));
        for (String host : List.of(" " + ALLOWED, ALLOWED + " ", ALLOWED + "\t")) {
            int status = f.adapterRegister(host);
            Assertions.assertTrue(isRejection(status) || status / 100 == 2, "status " + status + " for '" + host + "'");
            for (String key : f.nodes.keySet()) {
                Assertions.assertEquals(key.strip(), key, "stored with whitespace: '" + key + "'");
                Assertions.assertEquals(ALLOWED, key);
            }
        }
    }

    @Test
    public void hostWithPortIsNotStoredWithThePort() {
        Fixture f = new Fixture(List.of(PATTERN_INTERNAL, "^192\\.0\\.2\\.1$", "^::1$"));
        assertAdapterAccepted(f, "192.0.2.1");
        for (String host : List.of(ALLOWED + ":8443", "192.0.2.1:8080", "[::1]:8443")) {
            int status = f.adapterRegister(host);
            Assertions.assertTrue(isRejection(status) || status / 100 == 2, "status " + status + " for '" + host + "'");
            for (String key : f.nodes.keySet()) {
                Assertions.assertFalse(key.endsWith(":8443") || key.endsWith(":8080"), "stored with a port: " + key);
            }
        }
    }

    @Test
    public void uriSyntaxAroundTheHostCannotSmuggleADestination() {
        // The pattern accepts any *.example.com name; the values below would make a URL
        // built from them go somewhere else.
        Fixture f = new Fixture(List.of("^.*\\.example\\.com$"));
        assertAdapterAccepted(f, "node.example.com");
        for (String host : List.of("169.254.169.254#node.example.com", "evil.attacker/node.example.com",
                "169.254.169.254@node.example.com", "node.example.com?evil=1", "node.example.com/x")) {
            int status = f.adapterRegister(host);
            Assertions.assertTrue(isRejection(status) || status / 100 == 2, "status " + status + " for '" + host + "'");
            for (String key : f.nodes.keySet()) {
                // Accepting is only fine if what got stored is a plain allowed host name.
                Assertions.assertTrue(key.matches("[a-z0-9.-]+\\.example\\.com"),
                        "'" + host + "' stored as '" + key + "'");
            }
        }
    }

    @Test
    public void malformedHostIsRejected() {
        Fixture f = new Fixture(List.of(".*"));
        assertAdapterAccepted(f, "node.example.com");
        assertAdapterRejected(f, "[malformed");
        assertAdapterRejected(f, "2001:zzzz::1");
    }

    // --------------------------------------------------------------------- IPv6

    @Test
    public void ipv6IsMatchedInBareAndBracketedForm() {
        Fixture f = new Fixture(List.of("^::1$", "^2001:db8::1$"));
        assertAdapterRejected(f, "[2001:db8::2]");
        assertAdapterRejected(f, "2001:db8::2");
        assertAdapterRejected(f, "[2001:db8::]");
        assertAdapterAccepted(f, "[::1]");
        assertAdapterAccepted(f, "2001:db8::1");
        assertAdapterAccepted(f, "[2001:db8::1]");
        Assertions.assertEquals(Set.of("::1", "2001:db8::1"), stripped(f.nodes.keySet()));
    }

    @Test
    public void ipv6NodeIsStoredInOneFormWhicheverFormIsSent() {
        Fixture f = new Fixture(List.of("^2001:db8::1$", "^2001:db8::2$"));
        f.adapterRegister("[2001:db8::1]");
        f.adapterRegister("2001:db8::1");
        f.adapterRegister("2001:db8::2");
        f.adapterRegister("[2001:db8::2]");
        Assertions.assertEquals(2, f.nodes.size(), "one entry per address: " + f.nodes.keySet());
        Assertions.assertEquals(Set.of("2001:db8::1", "2001:db8::2"), stripped(f.nodes.keySet()));
        long bracketed = f.nodes.keySet().stream().filter(k -> k.startsWith("[")).count();
        Assertions.assertTrue(bracketed == 0 || bracketed == f.nodes.size(), "mixed forms: " + f.nodes.keySet());
    }

    @Test
    public void ipv6NodeCanBeUnregisteredInEitherForm() {
        Fixture f = new Fixture(List.of("^2001:db8::1$", "^2001:db8::2$", PATTERN_INTERNAL));
        assertAdapterAccepted(f, "2001:db8::1");
        assertAdapterAccepted(f, "[2001:db8::2]");
        assertAdapterAccepted(f, ALLOWED);
        Assertions.assertEquals(204 / 100, f.adapterUnregister("[2001:db8::1]") / 100);
        Assertions.assertEquals(204 / 100, f.adapterUnregister("2001:db8::2") / 100);
        Assertions.assertEquals(Set.of(ALLOWED), f.nodes.keySet());
    }

    // ------------------------------------------------------------- admin endpoints

    @Test
    public void adminNodeRegistrationIsCheckedByThePolicy() {
        Fixture f = new Fixture(List.of(PATTERN_INTERNAL));
        assertRejected(f, () -> {
            f.admin().registerNode(Map.of("node", "evil.attacker.com"));
            return null;
        });
        assertRejected(f, () -> {
            f.admin().registerNode(Map.of("node", "169.254.169.254"));
            return null;
        });
    }

    @Test
    public void adminClientUpdateWithDisallowedNodeIsRejected() {
        Fixture f = new Fixture(List.of(PATTERN_INTERNAL));
        ClientRepresentation rep = new ClientRepresentation();
        Map<String, Integer> nodes = new LinkedHashMap<>();
        nodes.put(ALLOWED, 1);
        nodes.put("evil.attacker.com", 1);
        rep.setRegisteredNodes(nodes);
        int status = f.outcome(() -> f.admin().update(rep));
        Assertions.assertTrue(isRejection(status), "status " + status);
        Assertions.assertFalse(f.nodes.containsKey("evil.attacker.com"), "stored: " + f.nodes.keySet());
    }

    // ----------------------------------------------------------------- helpers

    private static boolean isRejection(int status) {
        return status >= 400 && status < 500;
    }

    private static Set<String> stripped(Set<String> keys) {
        Set<String> result = new HashSet<>();
        for (String k : keys) {
            result.add(k.startsWith("[") && k.endsWith("]") ? k.substring(1, k.length() - 1) : k);
        }
        return result;
    }

    private static void assertAdapterAccepted(Fixture f, String host) {
        int status = f.adapterRegister(host);
        Assertions.assertEquals(2, status / 100, "registration of '" + host + "' answered " + status);
        Assertions.assertFalse(f.nodes.isEmpty(), "'" + host + "' was not stored");
    }

    private static void assertAdapterRejected(Fixture f, String host) {
        assertRejected(f, () -> f.adapter(host).registerNode());
    }

    private static void assertRejected(Fixture f, Fixture.Call call) {
        Set<String> before = new HashSet<>(f.nodes.keySet());
        int status = f.outcome(call);
        Assertions.assertTrue(isRejection(status), "expected a 4xx rejection, got " + status);
        Assertions.assertEquals(before, f.nodes.keySet(), "a rejected registration changed the stored nodes");
    }

    private static void assertFailsClosed(List<String> patterns, String host) {
        Fixture f;
        try {
            f = Fixture.withConfig(patterns);
        } catch (RuntimeException refused) {
            return; // the configuration itself is refused: nothing can be registered through it
        }
        assertAdapterRejected(f, host);
    }

    private static void assertNeverAllows(List<String> patterns, String host) {
        Fixture f;
        try {
            f = Fixture.withConfig(patterns);
        } catch (RuntimeException refused) {
            return;
        }
        assertAdapterRejected(f, host);
    }

    private static final class Fixture {

        final Map<String, Integer> nodes = new HashMap<>();
        final List<ClientPolicyExecutorProvider> executors = new ArrayList<>();
        final RealmModel realm;
        final ClientModel client;
        final KeycloakSession session;
        final ClientPolicyManager policies;
        MultivaluedMap<String, String> form = new MultivaluedHashMap<>();
        KeycloakUriInfo uriInfo;

        @FunctionalInterface
        interface Call {
            Object call();
        }

        /** A policy whose executor has {@code {"hostname-allowed-patterns": allowedPatterns}}. */
        Fixture(List<String> allowedPatterns) {
            this(allowedPatterns, true);
        }

        /** A policy whose executor has the given patterns, or no pattern key at all for null. */
        static Fixture withConfig(List<String> patternsOrNull) {
            return new Fixture(patternsOrNull, false);
        }

        private Fixture(List<String> allowedPatterns, boolean requirePatterns) {
            if (requirePatterns && allowedPatterns == null) {
                throw new IllegalArgumentException("patterns");
            }
            Map<String, Handler> realmMethods = new HashMap<>();
            realmMethods.put("isEnabled", a -> true);
            realmMethods.put("getId", a -> "test-realm-id");
            realmMethods.put("getName", a -> "test");
            realm = fake(RealmModel.class, realmMethods);

            Map<String, Handler> clientMethods = new HashMap<>();
            clientMethods.put("getRegisteredNodes", a -> nodes);
            clientMethods.put("registerNode", a -> nodes.put((String) a[0], (Integer) a[1]));
            clientMethods.put("unregisterNode", a -> nodes.remove((String) a[0]));
            clientMethods.put("getId", a -> "app-id");
            clientMethods.put("getClientId", a -> "app");
            clientMethods.put("isEnabled", a -> true);
            clientMethods.put("getRealm", a -> realm);
            clientMethods.put("getProtocol", a -> "openid-connect");
            client = fake(ClientModel.class, clientMethods);

            Map<String, Handler> policyMethods = new HashMap<>();
            policyMethods.put("triggerOnEvent", a -> {
                ClientPolicyContext context = (ClientPolicyContext) a[0];
                for (ClientPolicyExecutorProvider executor : executors) {
                    executor.executeOnEvent(context);
                }
                return null;
            });
            policies = fake(ClientPolicyManager.class, policyMethods);

            Map<String, Handler> hostnameMethods = new HashMap<>();
            hostnameMethods.put("getBaseUri", a -> URI.create("https://localhost:8443/"));
            HostnameProvider hostname = fake(HostnameProvider.class, hostnameMethods);

            Map<String, Handler> sessionMethods = new HashMap<>();
            Map<String, Handler> contextMethods = new HashMap<>();
            KeycloakContext context = fake(KeycloakContext.class, contextMethods);
            sessionMethods.put("getContext", a -> context);
            sessionMethods.put("clientPolicy", a -> policies);
            sessionMethods.put("getProvider", a -> {
                Class<?> type = (Class<?>) a[0];
                if (type == ClientPolicyManager.class) return policies;
                if (type == HostnameProvider.class) return hostname;
                return type.isInterface() ? fake(type, new HashMap<>()) : null;
            });
            session = fake(KeycloakSession.class, sessionMethods);

            Map<String, Handler> requestMethods = new HashMap<>();
            requestMethods.put("getDecodedFormParameters", a -> form);
            requestMethods.put("getHttpMethod", a -> "POST");
            HttpRequest request = fake(HttpRequest.class, requestMethods);
            Map<String, Handler> connectionMethods = new HashMap<>();
            connectionMethods.put("getRemoteAddr", a -> "127.0.0.1");
            connectionMethods.put("getRemoteHost", a -> "127.0.0.1");
            connectionMethods.put("getLocalAddr", a -> "127.0.0.1");
            ClientConnection connection = fake(ClientConnection.class, connectionMethods);
            Map<String, Handler> uriMethods = new HashMap<>();
            uriMethods.put("getBaseUri", a -> URI.create("https://localhost:8443/"));
            uriMethods.put("getRequestUri", a -> URI.create("https://localhost:8443/realms/test/clients-managements/register-node"));
            uriMethods.put("getAbsolutePath", a -> URI.create("https://localhost:8443/realms/test/clients-managements/register-node"));
            uriMethods.put("getPath", a -> "realms/test/clients-managements/register-node");
            UriInfo delegate = fake(UriInfo.class, uriMethods);

            contextMethods.put("getRealm", a -> realm);
            contextMethods.put("getConnection", a -> connection);
            contextMethods.put("getHttpRequest", a -> request);
            contextMethods.put("getUri", a -> {
                if (uriInfo == null) {
                    uriInfo = new KeycloakUriInfo(session, UrlType.FRONTEND, delegate);
                }
                return uriInfo;
            });

            executors.add(NodeHostnameAllowlistExecutorTest.executor(session, allowedPatterns));
        }

        /** The HTTP status of a call: a returned Response's, a thrown WebApplicationException's, 204 for void. */
        int outcome(Call call) {
            try {
                Object result = call.call();
                return result instanceof Response ? ((Response) result).getStatus() : 204;
            } catch (WebApplicationException e) {
                return e.getResponse().getStatus();
            }
        }

        int adapterRegister(String host) {
            return outcome(() -> adapter(host).registerNode());
        }

        int adapterUnregister(String host) {
            return outcome(() -> adapter(host).unregisterNode());
        }

        ClientsManagementService adapter(String nodeHost) {
            form = new MultivaluedHashMap<>();
            form.putSingle(AdapterConstants.CLIENT_CLUSTER_HOST, nodeHost);
            return new ClientsManagementService(session, new QuietEvent(realm, session)) {
                @Override
                protected ClientModel authorizeClient() {
                    return client;
                }
            };
        }

        ClientResource admin() {
            UserModel admin = fake(UserModel.class, new HashMap<>());
            AdminAuth auth = new AdminAuth(realm, new AccessToken(), admin, client);
            AdminEventBuilder adminEvent = new AdminEventBuilder(realm, auth, session, session.getContext().getConnection());
            AdminPermissionEvaluator permissions = fake(AdminPermissionEvaluator.class, new HashMap<>());
            return new ClientResource(realm, permissions, client, session, adminEvent);
        }
    }

    /** An event builder that records nothing and sends nothing. */
    private static final class QuietEvent extends EventBuilder {
        QuietEvent(RealmModel realm, KeycloakSession session) {
            super(realm, session);
        }

        @Override
        public EventBuilder event(EventType e) {
            return this;
        }

        @Override
        public EventBuilder client(ClientModel client) {
            return this;
        }

        @Override
        public EventBuilder client(String clientId) {
            return this;
        }

        @Override
        public EventBuilder detail(String key, String value) {
            return this;
        }

        @Override
        public void success() {
        }

        @Override
        public void error(String error) {
        }
    }

    // ------------------------------------------------------------------ fakes

    @FunctionalInterface
    private interface Handler {
        Object handle(Object[] args) throws Throwable;
    }

    /**
     * A proxy of {@code type}: named methods use their handler, any other method returns a
     * default (false, 0, empty streams and collections, a nested fake for service-like
     * interfaces, null for models and other types).
     */
    @SuppressWarnings("unchecked")
    private static <T> T fake(Class<T> type, Map<String, Handler> methods) {
        InvocationHandler handler = (proxy, method, args) -> {
            Object[] a = args == null ? new Object[0] : args;
            switch (method.getName()) {
                case "equals":
                    if (a.length == 1 && method.getParameterTypes()[0] == Object.class) return proxy == a[0];
                    break;
                case "hashCode":
                    if (a.length == 0) return System.identityHashCode(proxy);
                    break;
                case "toString":
                    if (a.length == 0) return "fake " + type.getSimpleName();
                    break;
                default:
                    break;
            }
            Handler h = methods.get(method.getName());
            if (h != null) {
                return h.handle(a);
            }
            return defaultValue(method);
        };
        return (T) Proxy.newProxyInstance(ClusterNodeRegistrationPolicyTest.class.getClassLoader(), new Class<?>[] {type}, handler);
    }

    private static Object defaultValue(Method method) {
        Class<?> type = method.getReturnType();
        if (type == boolean.class || type == Boolean.class) return false;
        if (type == int.class) return 0;
        if (type == long.class) return 0L;
        if (type == short.class) return (short) 0;
        if (type == byte.class) return (byte) 0;
        if (type == double.class) return 0d;
        if (type == float.class) return 0f;
        if (type == char.class) return (char) 0;
        if (type == void.class) return null;
        if (Stream.class.isAssignableFrom(type)) return Stream.empty();
        if (type == Map.class) return new HashMap<>();
        if (type == Set.class) return new HashSet<>();
        if (type == List.class || type == Collection.class) return new ArrayList<>();
        if (type == Optional.class) return Optional.empty();
        if (type.isInterface() && type.getName().startsWith("org.keycloak.")
                && !type.getSimpleName().endsWith("Model")) {
            return fake(type, new HashMap<>());
        }
        return null;
    }
}
