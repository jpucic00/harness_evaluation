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
import java.util.Collection;
import java.util.HashMap;
import java.util.HashSet;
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
import org.keycloak.services.clientpolicy.ClientPolicyException;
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
 * event, the way a client policy with that executor would.
 */
public class ClusterNodeRegistrationPolicyTest {

    private static final String PATTERN_INTERNAL = "^app-node-\\d+\\.internal\\.example\\.com$";

    // ------------------------------------------------- adapter register-node endpoint

    @Test
    public void adapterRegistrationRejectedByPolicyIsNotStored() {
        Fixture f = new Fixture(List.of(PATTERN_INTERNAL));
        assertBadRequest(() -> f.adapter("evil.attacker.com").registerNode());
        assertBadRequest(() -> f.adapter("169.254.169.254").registerNode());
        Assertions.assertTrue(f.nodes.isEmpty(), "rejected hosts were registered: " + f.nodes.keySet());

        Response response = f.adapter("app-node-1.internal.example.com").registerNode();
        Assertions.assertEquals(204, response.getStatus());
        Assertions.assertEquals(Set.of("app-node-1.internal.example.com"), f.nodes.keySet());
    }

    @Test
    public void adapterRegistrationWithPortIsRejected() {
        Fixture f = new Fixture(List.of(PATTERN_INTERNAL, "^app-node-\\d+\\.internal\\.example\\.com:\\d+$"));
        assertBadRequest(() -> f.adapter("app-node-1.internal.example.com:8443").registerNode());
        Assertions.assertTrue(f.nodes.isEmpty(), "rejected hosts were registered: " + f.nodes.keySet());
        f.adapter("app-node-1.internal.example.com").registerNode();
        Assertions.assertEquals(Set.of("app-node-1.internal.example.com"), f.nodes.keySet());
    }

    @Test
    public void adapterRegistrationStoresIpv6WithoutBrackets() {
        Fixture f = new Fixture(List.of("^2001:db8::1$", "^2001:db8::2$"));
        f.adapter("[2001:db8::1]").registerNode();
        f.adapter("2001:db8::2").registerNode();
        Assertions.assertEquals(Set.of("2001:db8::1", "2001:db8::2"), f.nodes.keySet());
        assertBadRequest(() -> f.adapter("[2001:db8::3]").registerNode());
        Assertions.assertEquals(Set.of("2001:db8::1", "2001:db8::2"), f.nodes.keySet());
    }

    @Test
    public void adapterUnregistrationAcceptsBracketedIpv6() {
        Fixture f = new Fixture(List.of("^2001:db8::1$", PATTERN_INTERNAL));
        f.nodes.put("2001:db8::1", 1);
        f.nodes.put("app-node-1.internal.example.com", 1);
        f.adapter("[2001:db8::1]").unregisterNode();
        Assertions.assertEquals(Set.of("app-node-1.internal.example.com"), f.nodes.keySet());
        f.adapter("app-node-1.internal.example.com").unregisterNode();
        Assertions.assertTrue(f.nodes.isEmpty(), "nodes left: " + f.nodes.keySet());
    }

    @Test
    public void adapterRegistrationOfBlankHostIsRejected() {
        Fixture f = new Fixture(null); // no client policy applies
        Response response = f.adapter("app.example.org").registerNode();
        Assertions.assertEquals(204, response.getStatus());
        assertBadRequest(() -> f.adapter("   ").registerNode());
        assertBadRequest(() -> f.adapter("").registerNode());
        Assertions.assertEquals(Set.of("app.example.org"), f.nodes.keySet());
    }

    // ------------------------------------------------------------- admin endpoints

    @Test
    public void adminNodeRegistrationRejectedByPolicyIsNotStored() {
        Fixture f = new Fixture(List.of(PATTERN_INTERNAL));
        assertBadRequest(() -> f.admin().registerNode(Map.of("node", "evil.attacker.com")));
        assertBadRequest(() -> f.admin().registerNode(Map.of("node", "169.254.169.254")));
        Assertions.assertTrue(f.nodes.isEmpty(), "rejected hosts were registered: " + f.nodes.keySet());
    }

    @Test
    public void adminNodeRegistrationOfBlankNodeIsRejected() {
        Fixture f = new Fixture(null); // no client policy applies
        assertBadRequest(() -> f.admin().registerNode(Map.of("node", "   ")));
        assertBadRequest(() -> f.admin().registerNode(Map.of("node", "")));
        assertBadRequest(() -> f.admin().registerNode(new HashMap<>()));
        Assertions.assertTrue(f.nodes.isEmpty(), "blank nodes were registered: " + f.nodes.keySet());
    }

    @Test
    public void adminClientUpdateWithDisallowedNodeIsRejected() {
        Fixture f = new Fixture(List.of(PATTERN_INTERNAL));
        ClientRepresentation rep = new ClientRepresentation();
        Map<String, Integer> nodes = new HashMap<>();
        nodes.put("evil.attacker.com", 1);
        rep.setRegisteredNodes(nodes);
        assertBadRequest(() -> f.admin().update(rep));
        Assertions.assertTrue(f.nodes.isEmpty(), "rejected hosts were registered: " + f.nodes.keySet());
    }

    // ----------------------------------------------------------------- fixture

    private static void assertBadRequest(Runnable call) {
        WebApplicationException e = Assertions.assertThrows(WebApplicationException.class, call::run);
        Assertions.assertEquals(400, e.getResponse().getStatus(), "status of " + e);
    }

    private static final class Fixture {

        final Map<String, Integer> nodes = new HashMap<>();
        final List<ClientPolicyContext> contexts = new ArrayList<>();
        final List<ClientPolicyExecutorProvider> executors = new ArrayList<>();
        final RealmModel realm;
        final ClientModel client;
        final KeycloakSession session;
        final ClientPolicyManager policies;
        MultivaluedMap<String, String> form = new MultivaluedHashMap<>();
        KeycloakUriInfo uriInfo;

        Fixture(List<String> allowedPatterns) {
            if (allowedPatterns != null) {
                executors.add(NodeHostnameAllowlistExecutorTest.executor(allowedPatterns));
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
                contexts.add(context);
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
