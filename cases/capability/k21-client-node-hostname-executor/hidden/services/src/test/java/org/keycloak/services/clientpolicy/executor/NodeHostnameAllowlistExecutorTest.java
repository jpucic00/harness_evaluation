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
package org.keycloak.services.clientpolicy.executor;

import java.lang.reflect.Proxy;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.Iterator;
import java.util.List;
import java.util.Map;
import java.util.ServiceConfigurationError;
import java.util.ServiceLoader;

import org.keycloak.Config;
import org.keycloak.models.KeycloakSession;
import org.keycloak.provider.ProviderConfigProperty;
import org.keycloak.representations.idm.ClientPolicyExecutorConfigurationRepresentation;
import org.keycloak.services.clientpolicy.ClientPolicyEvent;
import org.keycloak.services.clientpolicy.ClientPolicyException;
import org.keycloak.util.JsonSerialization;

import org.junit.jupiter.api.Assertions;
import org.junit.jupiter.api.Test;

/**
 * The {@code secure-client-node-hostname} client policy executor, looked up by its provider
 * id among the registered executor factories and configured the way client policies
 * configure executors (JSON mapped onto the executor's configuration class). Only the
 * provider id and the configuration key are fixed; the executor's own classes, its
 * node-registration event and context are free. How hosts are judged is tested through
 * the registration endpoints (ClusterNodeRegistrationPolicyTest).
 */
public class NodeHostnameAllowlistExecutorTest {

    public static final String PROVIDER_ID = "secure-client-node-hostname";
    public static final String CONFIG_KEY = "hostname-allowed-patterns";

    @Test
    public void factoryIsRegisteredWithPatternProperty() {
        ClientPolicyExecutorProviderFactory factory = factory();
        Assertions.assertEquals(PROVIDER_ID, factory.getId());
        boolean found = false;
        for (ProviderConfigProperty p : factory.getConfigProperties()) {
            found |= CONFIG_KEY.equals(p.getName());
        }
        Assertions.assertTrue(found, "no '" + CONFIG_KEY + "' config property");
        Assertions.assertEquals(PROVIDER_ID, executor(stubSession(), List.of("^a\\.example\\.com$")).getProviderId());
    }

    @Test
    public void unrelatedEventsAreIgnored() throws ClientPolicyException {
        // Even a fail-closed executor (no patterns) must not interfere with other client
        // policy events: a client under such a policy still has to log in, get tokens, ...
        List<ClientPolicyExecutorProvider> executors = List.of(
                executor(stubSession(), Collections.emptyList()),
                executor(stubSession(), List.of("^a\\.example\\.com$")));
        ClientPolicyEvent[] events = {ClientPolicyEvent.AUTHORIZATION_REQUEST, ClientPolicyEvent.TOKEN_REQUEST,
                ClientPolicyEvent.TOKEN_REFRESH, ClientPolicyEvent.USERINFO_REQUEST, ClientPolicyEvent.LOGOUT_REQUEST};
        for (ClientPolicyExecutorProvider executor : executors) {
            for (ClientPolicyEvent event : events) {
                executor.executeOnEvent(() -> event);
            }
        }
    }

    // ----------------------------------------------------------------- helpers

    static ClientPolicyExecutorProviderFactory factory() {
        Iterator<ClientPolicyExecutorProviderFactory> it =
                ServiceLoader.load(ClientPolicyExecutorProviderFactory.class).iterator();
        List<String> ids = new ArrayList<>();
        for (int i = 0; i < 1000; i++) {
            ClientPolicyExecutorProviderFactory factory;
            try {
                if (!it.hasNext()) {
                    break;
                }
                factory = it.next();
            } catch (ServiceConfigurationError e) {
                continue;
            }
            ids.add(factory.getId());
            if (PROVIDER_ID.equals(factory.getId())) {
                factory.init(scope());
                return factory;
            }
        }
        throw new AssertionError("no client policy executor factory with id '" + PROVIDER_ID
                + "' is registered; found " + ids);
    }

    /**
     * An executor created for {@code session} and configured with
     * {@code {"hostname-allowed-patterns": patterns}} ({@code {}} when patterns is null).
     */
    @SuppressWarnings({"unchecked", "rawtypes"})
    public static ClientPolicyExecutorProvider executor(KeycloakSession session, List<String> patterns) {
        ClientPolicyExecutorProvider executor = factory().create(session);
        Map<String, Object> json = new HashMap<>();
        if (patterns != null) {
            json.put(CONFIG_KEY, new ArrayList<>(patterns));
        }
        Class<? extends ClientPolicyExecutorConfigurationRepresentation> type = executor.getExecutorConfigurationClass();
        ClientPolicyExecutorConfigurationRepresentation config = JsonSerialization.mapper.convertValue(json, type);
        executor.setupConfiguration(config);
        return executor;
    }

    private static KeycloakSession stubSession() {
        return (KeycloakSession) Proxy.newProxyInstance(KeycloakSession.class.getClassLoader(),
                new Class<?>[] {KeycloakSession.class}, (proxy, method, args) -> defaultValue(method.getReturnType()));
    }

    private static Config.Scope scope() {
        return (Config.Scope) Proxy.newProxyInstance(Config.Scope.class.getClassLoader(),
                new Class<?>[] {Config.Scope.class}, (proxy, method, args) -> {
                    if (args != null && args.length == 2 && method.getName().startsWith("get")) {
                        return args[1];
                    }
                    if (method.getName().equals("scope") || method.getName().equals("root")) {
                        return scope();
                    }
                    if (method.getName().equals("getPropertyNames")) {
                        return Collections.emptySet();
                    }
                    return defaultValue(method.getReturnType());
                });
    }

    private static Object defaultValue(Class<?> type) {
        if (type == boolean.class) return false;
        if (type == int.class) return 0;
        if (type == long.class) return 0L;
        if (type == short.class) return (short) 0;
        if (type == byte.class) return (byte) 0;
        if (type == double.class) return 0d;
        if (type == float.class) return 0f;
        if (type == char.class) return (char) 0;
        return null;
    }
}
