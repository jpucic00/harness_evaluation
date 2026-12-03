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
import java.util.Arrays;
import java.util.Collections;
import java.util.HashMap;
import java.util.Iterator;
import java.util.List;
import java.util.Map;
import java.util.ServiceConfigurationError;
import java.util.ServiceLoader;

import org.keycloak.Config;
import org.keycloak.OAuthErrorException;
import org.keycloak.models.KeycloakSession;
import org.keycloak.provider.ProviderConfigProperty;
import org.keycloak.representations.idm.ClientPolicyExecutorConfigurationRepresentation;
import org.keycloak.services.clientpolicy.ClientPolicyEvent;
import org.keycloak.services.clientpolicy.ClientPolicyException;
import org.keycloak.services.clientpolicy.context.ClientNodeRegistrationContext;
import org.keycloak.util.JsonSerialization;

import org.junit.jupiter.api.Assertions;
import org.junit.jupiter.api.Test;

/**
 * Behaviour of the {@code secure-client-node-hostname} client policy executor, looked up
 * by its provider id among the registered executor factories and configured the way
 * client policies configure executors (JSON mapped onto the executor's configuration
 * class). Based on the upstream unit test; error details are not compared.
 */
public class NodeHostnameAllowlistExecutorTest {

    private static final String PROVIDER_ID = "secure-client-node-hostname";
    private static final String CONFIG_KEY = "hostname-allowed-patterns";

    private static final String PATTERN_INTERNAL = "^app-node-\\d+\\.internal\\.example\\.com$";
    private static final String PATTERN_LEGACY = "^legacy\\.prod\\.example\\.com$";

    // ----------------------------------------------------------------- factory

    @Test
    public void factoryIsRegisteredWithMultivaluedPatternProperty() {
        ClientPolicyExecutorProviderFactory factory = factory();
        Assertions.assertEquals(PROVIDER_ID, factory.getId());
        ProviderConfigProperty property = null;
        for (ProviderConfigProperty p : factory.getConfigProperties()) {
            if (CONFIG_KEY.equals(p.getName())) {
                property = p;
            }
        }
        Assertions.assertNotNull(property, "no '" + CONFIG_KEY + "' config property");
        Assertions.assertEquals(ProviderConfigProperty.MULTIVALUED_STRING_TYPE, property.getType());
        Assertions.assertEquals(PROVIDER_ID, executor(List.of(PATTERN_INTERNAL)).getProviderId());
    }

    // ------------------------------------------------------- allowlist matching

    @Test
    public void validHostnameMatchingSinglePatternPasses() throws ClientPolicyException {
        ClientPolicyExecutorProvider executor = executor(List.of(PATTERN_INTERNAL));
        assertPasses(executor, "app-node-1.internal.example.com");
        assertPasses(executor, "app-node-42.internal.example.com");
    }

    @Test
    public void hostnameMatchingSecondOfTwoPatternsPasses() throws ClientPolicyException {
        ClientPolicyExecutorProvider executor = executor(List.of(PATTERN_INTERNAL, PATTERN_LEGACY));
        assertPasses(executor, "app-node-1.internal.example.com");
        assertPasses(executor, "legacy.prod.example.com");
        assertRejected(executor, "legacy.test.example.com");
    }

    @Test
    public void hostnameNotMatchingAnyPatternIsRejected() throws ClientPolicyException {
        ClientPolicyExecutorProvider executor = executor(List.of(PATTERN_INTERNAL));
        assertPasses(executor, "app-node-1.internal.example.com");
        assertRejected(executor, "evil.attacker.com");
        assertRejected(executor, "169.254.169.254");
    }

    @Test
    public void patternMustMatchTheWholeHostname() throws ClientPolicyException {
        ClientPolicyExecutorProvider executor = executor(List.of("app-node-\\d+\\.internal\\.example\\.com"));
        assertPasses(executor, "app-node-1.internal.example.com");
        assertRejected(executor, "evil.app-node-1.internal.example.com");
        assertRejected(executor, "app-node-1.internal.example.com.evil.org");
    }

    @Test
    public void subdomainPrefixBypassIsRejected() throws ClientPolicyException {
        ClientPolicyExecutorProvider executor = executor(List.of(PATTERN_INTERNAL));
        assertPasses(executor, "app-node-1.internal.example.com");
        assertRejected(executor, "evil.app-node-1.internal.example.com");
    }

    @Test
    public void mixedCaseHostnameIsLowercasedBeforeMatching() throws ClientPolicyException {
        ClientPolicyExecutorProvider executor = executor(List.of(PATTERN_INTERNAL));
        assertPasses(executor, "App-Node-1.Internal.Example.Com");
        assertPasses(executor, "APP-NODE-2.INTERNAL.EXAMPLE.COM");
    }

    @Test
    public void ipv4AddressesAreMatchedAgainstPatterns() throws ClientPolicyException {
        ClientPolicyExecutorProvider executor = executor(List.of("^192\\.168\\.1\\.\\d+$"));
        assertPasses(executor, "192.168.1.10");
        assertRejected(executor, "10.0.0.1");
    }

    // ----------------------------------------------------- fail-closed configuration

    @Test
    public void noPatternsConfiguredFailsClosed() throws ClientPolicyException {
        assertPasses(executor(List.of(PATTERN_INTERNAL)), "app-node-1.internal.example.com");
        assertRejected(executor(Collections.emptyList()), "app-node-1.internal.example.com");
    }

    @Test
    public void missingPatternListFailsClosed() throws ClientPolicyException {
        assertPasses(executor(List.of(PATTERN_INTERNAL)), "app-node-1.internal.example.com");
        assertRejected(executor(null), "app-node-1.internal.example.com");
    }

    @Test
    public void allPatternsInvalidFailsClosed() throws ClientPolicyException {
        assertPasses(executor(List.of(PATTERN_INTERNAL)), "app-node-1.internal.example.com");
        assertRejected(executor(List.of("[invalid", "(unclosed")), "app-node-1.internal.example.com");
    }

    @Test
    public void malformedPatternIsSkippedAndValidPatternStillApplies() throws ClientPolicyException {
        ClientPolicyExecutorProvider executor = executor(List.of("[bad", PATTERN_INTERNAL));
        assertPasses(executor, "app-node-1.internal.example.com");
        assertRejected(executor, "evil.attacker.com");
    }

    @Test
    public void nullPatternEntriesAreSkipped() throws ClientPolicyException {
        ClientPolicyExecutorProvider executor = executor(Arrays.asList(null, PATTERN_INTERNAL));
        assertPasses(executor, "app-node-1.internal.example.com");
        assertRejected(executor, "evil.attacker.com");
        assertRejected(executor(Arrays.asList(null, null)), "app-node-1.internal.example.com");
    }

    @Test
    public void overLengthPatternIsSkipped() throws ClientPolicyException {
        // "^node\.example\.com$|xxx...": matches node.example.com, padded to a given length
        String longest = "^node\\.example\\.com$|" + "x".repeat(279);
        String tooLong = longest + "x";
        Assertions.assertEquals(300, longest.length());
        assertPasses(executor(List.of(longest)), "node.example.com");
        assertRejected(executor(List.of(tooLong)), "node.example.com");
        ClientPolicyExecutorProvider executor = executor(List.of(tooLong, PATTERN_INTERNAL));
        assertPasses(executor, "app-node-1.internal.example.com");
        assertRejected(executor, "node.example.com");
    }

    // -------------------------------------------------------------- host syntax

    @Test
    public void emptyOrNullHostnameIsRejected() throws ClientPolicyException {
        ClientPolicyExecutorProvider executor = executor(List.of(".*"));
        assertPasses(executor, "app-node-1.internal.example.com");
        assertRejected(executor, "");
        assertRejected(executor, (String) null);
        assertRejected(executor, "   ");
    }

    @Test
    public void emptyHostListIsRejected() throws ClientPolicyException {
        ClientPolicyExecutorProvider executor = executor(List.of(".*"));
        assertPasses(executor, "app-node-1.internal.example.com");
        assertRejectedList(executor, Collections.emptyList());
    }

    @Test
    public void leadingOrTrailingWhitespaceIsRejected() throws ClientPolicyException {
        ClientPolicyExecutorProvider executor = executor(List.of(PATTERN_INTERNAL, "^\\s*app-node-\\d+\\.internal\\.example\\.com\\s*$"));
        assertPasses(executor, "app-node-1.internal.example.com");
        assertRejected(executor, " app-node-1.internal.example.com");
        assertRejected(executor, "app-node-1.internal.example.com ");
        assertRejected(executor, "app-node-1.internal.example.com\t");
    }

    @Test
    public void portSuffixIsRejectedEvenWhenPatternAllowsIt() throws ClientPolicyException {
        ClientPolicyExecutorProvider executor = executor(List.of(PATTERN_INTERNAL, "^app-node-\\d+\\.internal\\.example\\.com:\\d+$", "^192\\.0\\.2\\.1(:\\d+)?$"));
        assertPasses(executor, "app-node-1.internal.example.com");
        assertPasses(executor, "192.0.2.1");
        assertRejected(executor, "app-node-1.internal.example.com:8443");
        assertRejected(executor, "192.0.2.1:8080");
    }

    @Test
    public void uriStructuralCharactersAreRejected() throws ClientPolicyException {
        ClientPolicyExecutorProvider executor = executor(List.of("^.*\\.example\\.com$"));
        assertPasses(executor, "node.example.com");
        assertRejected(executor, "169.254.169.254#node.example.com");
        assertRejected(executor, "evil.attacker/node.example.com");
        assertRejected(executor, "169.254.169.254@node.example.com");
        assertRejected(executor, "node.example.com?evil=1");
    }

    @Test
    public void malformedHostIsRejected() throws ClientPolicyException {
        ClientPolicyExecutorProvider executor = executor(List.of(".*"));
        assertPasses(executor, "node.example.com");
        assertRejected(executor, "[malformed");
        assertRejected(executor, "2001:zzzz::1");
    }

    @Test
    public void hostnameLengthIsLimitedTo253Characters() throws ClientPolicyException {
        ClientPolicyExecutorProvider executor = executor(List.of(".*"));
        // Labels stay within DNS's 63 characters, so only the total length decides.
        String labels = ("a".repeat(63) + ".").repeat(3);
        assertPasses(executor, labels + "b".repeat(61));
        assertRejected(executor, labels + "b".repeat(62));
        assertRejected(executor, labels + "b".repeat(63) + ".c");
    }

    // --------------------------------------------------------------------- IPv6

    @Test
    public void bareAndBracketedIpv6AreMatchedWithoutBrackets() throws ClientPolicyException {
        ClientPolicyExecutorProvider executor = executor(List.of("^::1$", "^2001:db8::1$"));
        assertPasses(executor, "::1");
        assertPasses(executor, "[::1]");
        assertPasses(executor, "2001:db8::1");
        assertPasses(executor, "[2001:db8::1]");
        assertRejected(executor, "[2001:db8::2]");
        assertRejected(executor, "2001:db8::2");
    }

    @Test
    public void bracketedPatternDoesNotMatchIpv6() throws ClientPolicyException {
        assertPasses(executor(List.of("^::1$")), "[::1]");
        assertRejected(executor(List.of("^\\[::1\\]$")), "[::1]");
    }

    @Test
    public void bracketedIpv6WithPortIsRejected() throws ClientPolicyException {
        ClientPolicyExecutorProvider executor = executor(List.of("^::1$", "^\\[::1\\]:\\d+$", "^::1:\\d+$"));
        assertPasses(executor, "[::1]");
        assertRejected(executor, "[::1]:8443");
    }

    @Test
    public void bareIpv6LastGroupIsNotAPort() throws ClientPolicyException {
        ClientPolicyExecutorProvider executor = executor(List.of("^2001:db8::1:8443$"));
        assertPasses(executor, "2001:db8::1:8443");
    }

    @Test
    public void ipv4MappedIpv6Passes() throws ClientPolicyException {
        ClientPolicyExecutorProvider executor = executor(List.of("^::ffff:192\\.0\\.2\\.1$"));
        assertPasses(executor, "::ffff:192.0.2.1");
        assertRejected(executor, "::ffff:192.0.2.2");
    }

    // -------------------------------------------------------- events and batches

    @Test
    public void otherEventsAreIgnored() throws ClientPolicyException {
        ClientPolicyExecutorProvider executor = executor(Collections.emptyList());
        assertRejected(executor, "evil.host.com");
        executor.executeOnEvent(new ClientNodeRegistrationContext(null, List.of("evil.host.com"), ClientPolicyEvent.TOKEN_REQUEST));
        executor.executeOnEvent(new ClientNodeRegistrationContext(null, List.of("evil.host.com"), ClientPolicyEvent.UPDATE));
        executor.executeOnEvent(() -> ClientPolicyEvent.REGISTER);
    }

    @Test
    public void multipleValidHostsPass() throws ClientPolicyException {
        ClientPolicyExecutorProvider executor = executor(List.of("^192\\.168\\.1\\.\\d+$"));
        executor.executeOnEvent(new ClientNodeRegistrationContext(null,
                List.of("192.168.1.10", "192.168.1.11", "192.168.1.12"), ClientPolicyEvent.REGISTER_NODE));
        assertRejected(executor, "10.0.0.1");
    }

    @Test
    public void oneInvalidHostRejectsTheWholeBatch() throws ClientPolicyException {
        ClientPolicyExecutorProvider executor = executor(List.of("^192\\.168\\.1\\.\\d+$"));
        assertPasses(executor, "192.168.1.10");
        assertRejectedList(executor, List.of("192.168.1.10", "evil.attacker.com", "192.168.1.11"));
        assertRejectedList(executor, List.of("192.168.1.10", "192.168.1.11", "192.168.1.12:80"));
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

    @SuppressWarnings({"unchecked", "rawtypes"})
    public static ClientPolicyExecutorProvider executor(List<String> patterns) {
        ClientPolicyExecutorProvider executor = factory().create(session());
        Map<String, Object> json = new HashMap<>();
        if (patterns != null) {
            json.put(CONFIG_KEY, new ArrayList<>(patterns));
        }
        Class<? extends ClientPolicyExecutorConfigurationRepresentation> type = executor.getExecutorConfigurationClass();
        ClientPolicyExecutorConfigurationRepresentation config = JsonSerialization.mapper.convertValue(json, type);
        executor.setupConfiguration(config);
        return executor;
    }

    private static void assertPasses(ClientPolicyExecutorProvider executor, String host) throws ClientPolicyException {
        executor.executeOnEvent(new ClientNodeRegistrationContext(null, Collections.singletonList(host), ClientPolicyEvent.REGISTER_NODE));
    }

    private static void assertRejected(ClientPolicyExecutorProvider executor, String host) {
        assertRejectedList(executor, Collections.singletonList(host));
    }

    private static void assertRejectedList(ClientPolicyExecutorProvider executor, List<String> hosts) {
        ClientPolicyException e = Assertions.assertThrows(ClientPolicyException.class,
                () -> executor.executeOnEvent(new ClientNodeRegistrationContext(null, hosts, ClientPolicyEvent.REGISTER_NODE)),
                "expected the registration of " + hosts + " to be rejected");
        Assertions.assertEquals(OAuthErrorException.INVALID_REQUEST, e.getError(), "error for " + hosts);
    }

    private static KeycloakSession session() {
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
