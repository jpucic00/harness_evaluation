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
package org.keycloak.services.managers;

import java.lang.reflect.InvocationHandler;
import java.lang.reflect.Proxy;
import java.net.URI;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;

import jakarta.ws.rs.core.Response;

import org.keycloak.constants.AdapterConstants;
import org.keycloak.models.AuthenticatedClientSessionModel;
import org.keycloak.models.ClientModel;
import org.keycloak.models.KeycloakSession;
import org.keycloak.models.RealmModel;
import org.keycloak.protocol.oidc.OIDCConfigAttributes;

import org.junit.jupiter.api.Assertions;
import org.junit.jupiter.api.Test;

/**
 * URLs Keycloak calls for a client's cluster nodes and adapter sessions (node availability
 * test and not-before push per registered node, logout through the management URL or the
 * backchannel logout URL with {@code ${application.session.host}}) must be valid URLs when
 * the node host or {@code client_session_host} is a bare IPv6 address, and must not change
 * for host names and IPv4 addresses. Driven through ResourceAdminManager's existing
 * methods; the outgoing request is captured instead of sent.
 */
public class NodeCallbackUrlTest {

    @Test
    public void perNodeManagementUrlsBracketBareIpv6() throws Exception {
        Map<String, Integer> nodes = new LinkedHashMap<>();
        nodes.put("2001:db8::1", 1);
        nodes.put("192.0.2.1", 1);
        nodes.put("node.internal.example.com", 1);
        ClientModel client = client(nodes, "http://app.example.com:8080/k_mgmt", null);
        Capture manager = new Capture();
        manager.testNodesAvailability(realm(), client);

        Set<String> hosts = new HashSet<>();
        for (String url : manager.urls) {
            URI uri = new URI(url);
            Assertions.assertEquals(8080, uri.getPort(), url);
            Assertions.assertTrue(uri.getPath().startsWith("/k_mgmt"), url);
            hosts.add(uri.getHost());
        }
        Assertions.assertEquals(Set.of("[2001:db8::1]", "192.0.2.1", "node.internal.example.com"), hosts,
                "hosts of " + manager.urls);
    }

    @Test
    public void logoutThroughManagementUrlBracketsBareIpv6SessionHost() throws Exception {
        ClientModel client = client(new HashMap<>(), "http://" + ResourceAdminManager.CLIENT_SESSION_HOST_PROPERTY + "/k_logout", null);
        Assertions.assertEquals("[2001:db8::1]", logoutHost(client, "2001:db8::1"));
        Assertions.assertEquals("[2001:db8::2]", logoutHost(client, "[2001:db8::2]"));
        Assertions.assertEquals("192.0.2.1", logoutHost(client, "192.0.2.1"));
        Assertions.assertEquals("node.example.com", logoutHost(client, "node.example.com"));
    }

    @Test
    public void backchannelLogoutBracketsBareIpv6SessionHost() throws Exception {
        Map<String, Integer> nodes = new HashMap<>();
        nodes.put("2001:db8::1", 1);
        nodes.put("node.example.com", 1);
        ClientModel client = client(nodes, null,
                "http://" + ResourceAdminManager.CLIENT_SESSION_HOST_PROPERTY + "/backchannel");
        Assertions.assertEquals("[2001:db8::1]", backchannelHost(client, "2001:db8::1"));
        Assertions.assertEquals("[2001:db8::1]", backchannelHost(client, "[2001:db8::1]"));
        Assertions.assertEquals("node.example.com", backchannelHost(client, "node.example.com"));
    }

    // ----------------------------------------------------------------- helpers

    private static String logoutHost(ClientModel client, String sessionHost) throws Exception {
        Capture manager = new Capture();
        manager.logoutClientSession(realm(), client, clientSession(sessionHost));
        Assertions.assertEquals(1, manager.urls.size(), "logout requests: " + manager.urls);
        return new URI(manager.urls.get(0)).getHost();
    }

    private static String backchannelHost(ClientModel client, String sessionHost) throws Exception {
        Capture manager = new Capture();
        manager.logoutClientSessionWithBackchannelLogoutUrl(client, clientSession(sessionHost));
        Assertions.assertEquals(1, manager.urls.size(), "backchannel logout requests: " + manager.urls);
        return new URI(manager.urls.get(0)).getHost();
    }

    /** Records the URLs ResourceAdminManager would call. */
    private static final class Capture extends ResourceAdminManager {
        final List<String> urls = new ArrayList<>();

        Capture() {
            super(fake(KeycloakSession.class, new HashMap<>()));
        }

        @Override
        protected boolean sendTestNodeAvailabilityRequest(RealmModel realm, ClientModel client, String managementUrl) {
            urls.add(managementUrl);
            return true;
        }

        @Override
        protected boolean sendPushRevocationPolicyRequest(RealmModel realm, ClientModel resource, int notBefore, String managementUrl) {
            urls.add(managementUrl);
            return true;
        }

        @Override
        protected Response sendLogoutRequest(RealmModel realm, ClientModel resource, List<String> adapterSessionIds,
                List<String> userSessions, int notBefore, String managementUrl) {
            urls.add(managementUrl);
            return Response.ok().build();
        }

        @Override
        protected Response sendBackChannelLogoutRequestToClientUri(ClientModel resource,
                AuthenticatedClientSessionModel clientSessionModel, String managementUrl) {
            urls.add(managementUrl);
            return Response.ok().build();
        }
    }

    private static RealmModel realm() {
        Map<String, Handler> methods = new HashMap<>();
        methods.put("getName", a -> "test");
        methods.put("getId", a -> "test-realm-id");
        return fake(RealmModel.class, methods);
    }

    private static ClientModel client(Map<String, Integer> nodes, String managementUrl, String backchannelLogoutUrl) {
        Map<String, String> attributes = new HashMap<>();
        if (backchannelLogoutUrl != null) {
            attributes.put(OIDCConfigAttributes.BACKCHANNEL_LOGOUT_URL, backchannelLogoutUrl);
        }
        Map<String, Handler> methods = new HashMap<>();
        methods.put("getRegisteredNodes", a -> nodes);
        methods.put("getManagementUrl", a -> managementUrl);
        methods.put("getAttribute", a -> attributes.get((String) a[0]));
        methods.put("getAttributes", a -> attributes);
        methods.put("getClientId", a -> "app");
        methods.put("getId", a -> "app-id");
        methods.put("getProtocol", a -> "openid-connect");
        methods.put("getNodeReRegistrationTimeout", a -> 0);
        methods.put("unregisterNode", a -> nodes.remove((String) a[0]));
        return fake(ClientModel.class, methods);
    }

    private static AuthenticatedClientSessionModel clientSession(String host) {
        Map<String, String> notes = new HashMap<>();
        notes.put(AdapterConstants.CLIENT_SESSION_HOST, host);
        notes.put(AdapterConstants.CLIENT_SESSION_STATE, "adapter-session-1");
        Map<String, Handler> methods = new HashMap<>();
        methods.put("getNote", a -> notes.get((String) a[0]));
        methods.put("getNotes", a -> notes);
        methods.put("getId", a -> "client-session-1");
        return fake(AuthenticatedClientSessionModel.class, methods);
    }

    @FunctionalInterface
    private interface Handler {
        Object handle(Object[] args) throws Throwable;
    }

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
            Class<?> r = method.getReturnType();
            if (r == boolean.class) return false;
            if (r == int.class) return 0;
            if (r == long.class) return 0L;
            if (r == Map.class) return Collections.emptyMap();
            if (r == Set.class) return Collections.emptySet();
            if (r == List.class) return Collections.emptyList();
            return null;
        };
        return (T) Proxy.newProxyInstance(NodeCallbackUrlTest.class.getClassLoader(), new Class<?>[] {type}, handler);
    }
}
