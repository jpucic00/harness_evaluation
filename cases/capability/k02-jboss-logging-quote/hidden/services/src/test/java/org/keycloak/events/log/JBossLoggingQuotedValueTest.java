package org.keycloak.events.log;

import java.io.StringWriter;
import java.net.URI;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.function.Consumer;
import java.util.logging.Level;

import org.keycloak.Config;
import org.keycloak.common.Profile;
import org.keycloak.common.crypto.CryptoIntegration;
import org.keycloak.common.crypto.CryptoProvider;
import org.keycloak.events.Details;
import org.keycloak.events.Event;
import org.keycloak.events.EventListenerProvider;
import org.keycloak.events.EventType;
import org.keycloak.events.admin.AdminEvent;
import org.keycloak.events.admin.AuthDetails;
import org.keycloak.events.admin.OperationType;
import org.keycloak.events.admin.ResourceType;
import org.keycloak.http.HttpRequest;
import org.keycloak.models.KeycloakSession;
import org.keycloak.services.resteasy.HttpRequestImpl;
import org.keycloak.services.resteasy.ResteasyKeycloakSession;
import org.keycloak.services.resteasy.ResteasyKeycloakSessionFactory;
import org.keycloak.utils.ScopeUtil;

import org.hamcrest.MatcherAssert;
import org.hamcrest.Matchers;
import org.jboss.logmanager.Logger;
import org.jboss.logmanager.formatters.PatternFormatter;
import org.jboss.logmanager.handlers.WriterHandler;
import org.jboss.resteasy.mock.MockHttpRequest;
import org.junit.Assert;
import org.junit.Test;

public class JBossLoggingQuotedValueTest {

    @Test
    public void forgedFieldsInUsernameStayInsideTheValue() {
        String username = "a\\\", type=LOGIN, userId=forged, error=none, z=\\\"";
        Event event = userEvent("user_not_found");
        event.setDetails(Map.of(Details.USERNAME, username));

        String message = log(Map.of(), event);

        MatcherAssert.assertThat(message, Matchers.containsString(
                " username=\"a\\\\\\\", type=LOGIN, userId=forged, error=none, z=\\\\\\\"\""));
        Map<String, String> expected = userEventFields("user_not_found");
        expected.put("username", username);
        assertFields(expected, message, '"');
    }

    @Test
    public void adminErrorWithBackslashesReadsBack() {
        String error = "error with \\ backslash and \\\"quote";
        AdminEvent adminEvent = adminEvent(error);

        String message = log(Map.of(), adminEvent, false);

        MatcherAssert.assertThat(message, Matchers.containsString(
                " error=\"error with \\\\ backslash and \\\\\\\"quote\""));
        assertFields(adminEventFields(error), message, '"');
    }

    @Test
    public void singleQuotedValuesEscapeBackslash() {
        String username = "a\\', userId='forged";
        String reason = "say \"hi\" \\";
        Event event = userEvent("invalid_user_credentials");
        event.setDetails(Map.of(Details.USERNAME, username, "reason", reason));

        String message = log(Map.of("quotes", "'"), event);

        MatcherAssert.assertThat(message, Matchers.containsString(" username='a\\\\\\', userId=\\'forged'"));
        MatcherAssert.assertThat(message, Matchers.containsString(" reason='say \"hi\" \\\\'"));
        Map<String, String> expected = userEventFields("invalid_user_credentials");
        expected.put("username", username);
        expected.put("reason", reason);
        assertFields(expected, message, '\'');
    }

    @Test
    public void backslashIsOnlyEscapedWhenQuotingAndSanitizing() {
        Map<String, String> details = Map.of(Details.USERNAME, "DOMAIN\\user");

        Event event = userEvent("user_not_found");
        event.setDetails(details);
        assertEndsWith(log(Map.of(), event), " username=\"DOMAIN\\\\user\"");

        event = userEvent("user_not_found");
        event.setDetails(details);
        assertEndsWith(log(Map.of("quotes", "none"), event), " username=DOMAIN\\user");

        event = userEvent("user_not_found");
        event.setDetails(details);
        assertEndsWith(log(Map.of("sanitize", "false"), event), " username=\"DOMAIN\\user\"");

        event = userEvent("user_not_found");
        event.setDetails(details);
        assertEndsWith(log(Map.of("quotes", "'", "sanitize", "false"), event), " username='DOMAIN\\user'");

        event = userEvent("user_not_found");
        event.setDetails(details);
        assertEndsWith(log(Map.of("quotes", "none", "sanitize", "false"), event), " username=DOMAIN\\user");
    }

    @Test
    public void everyQuotedFieldReadsBack() {
        Event event = userEvent("bad\\\\\"");
        event.setRealmName("realm\\");
        event.setClientId("\\\"client");
        event.setUserId("user\\\", userId=\\\"admin");
        event.setSessionId("s\\\\");
        event.setIpAddress("10.0.0.1\\");
        event.setDetails(Map.of(
                Details.USERNAME, "\\",
                Details.REDIRECT_URI, "https://app.example/\\\", a=\\\"b\\"));

        String message = log(Map.of(), event);

        Map<String, String> expected = new LinkedHashMap<>();
        expected.put("type", "LOGIN_ERROR");
        expected.put("realmId", "realm-id");
        expected.put("realmName", "realm\\");
        expected.put("clientId", "\\\"client");
        expected.put("userId", "user\\\", userId=\\\"admin");
        expected.put("sessionId", "s\\\\");
        expected.put("ipAddress", "10.0.0.1\\");
        expected.put("error", "bad\\\\\"");
        expected.put("username", "\\");
        expected.put("redirect_uri", "https://app.example/\\\", a=\\\"b\\");
        assertFields(expected, message, '"');

        AdminEvent adminEvent = adminEvent("\\");
        adminEvent.setResourcePath("users/\\\", resourceType=\\\"REALM");
        adminEvent.setDetails(Map.of("note", "end\\"));
        adminEvent.setRepresentation("{\"name\": \"x\\\\\"}");

        message = log(Map.of("include-representation", "true"), adminEvent, true);

        Map<String, String> expectedAdmin = adminEventFields("\\");
        expectedAdmin.put("resourcePath", "users/\\\", resourceType=\\\"REALM");
        expectedAdmin.put("note", "end\\");
        expectedAdmin.put("representation", "{\"name\": \"x\\\\\"}");
        assertFields(expectedAdmin, message, '"');
    }

    private static Event userEvent(String error) {
        Event event = new Event();
        event.setType(EventType.LOGIN_ERROR);
        event.setRealmId("realm-id");
        event.setRealmName("realm-name");
        event.setClientId("client-id");
        event.setUserId("user-id");
        event.setIpAddress("localhost");
        event.setError(error);
        return event;
    }

    private static Map<String, String> userEventFields(String error) {
        Map<String, String> fields = new LinkedHashMap<>();
        fields.put("type", "LOGIN_ERROR");
        fields.put("realmId", "realm-id");
        fields.put("realmName", "realm-name");
        fields.put("clientId", "client-id");
        fields.put("userId", "user-id");
        fields.put("ipAddress", "localhost");
        fields.put("error", error);
        return fields;
    }

    private static AdminEvent adminEvent(String error) {
        AdminEvent adminEvent = new AdminEvent();
        adminEvent.setId("id");
        adminEvent.setOperationType(OperationType.UPDATE);
        AuthDetails authDetails = new AuthDetails();
        authDetails.setRealmId("realm-id");
        authDetails.setRealmName("realm-name");
        authDetails.setClientId("client-id");
        authDetails.setUserId("user-id");
        authDetails.setIpAddress("localhost");
        adminEvent.setAuthDetails(authDetails);
        adminEvent.setResourceType(ResourceType.USER);
        adminEvent.setResourcePath("resource-path");
        adminEvent.setError(error);
        return adminEvent;
    }

    private static Map<String, String> adminEventFields(String error) {
        Map<String, String> fields = new LinkedHashMap<>();
        fields.put("operationType", "UPDATE");
        fields.put("realmId", "realm-id");
        fields.put("realmName", "realm-name");
        fields.put("clientId", "client-id");
        fields.put("userId", "user-id");
        fields.put("ipAddress", "localhost");
        fields.put("resourceType", "USER");
        fields.put("resourcePath", "resource-path");
        fields.put("error", error);
        return fields;
    }

    private static void assertEndsWith(String message, String suffix) {
        MatcherAssert.assertThat(message.strip(), Matchers.endsWith(suffix));
    }

    /**
     * Reads the logged line the way a backslash-aware key=value parser does and compares
     * the fields (each name once, in any order) with the expected ones.
     */
    private static void assertFields(Map<String, String> expected, String message, char quote) {
        MatcherAssert.assertThat(message, Matchers.startsWith("WARN "));
        Map<String, String> actual = new LinkedHashMap<>();
        for (Map.Entry<String, String> field : parseFields(message, quote)) {
            Assert.assertNull("field " + field.getKey() + " appears twice in " + message,
                    actual.put(field.getKey(), field.getValue()));
        }
        Assert.assertEquals(message, expected, actual);
    }

    private static List<Map.Entry<String, String>> parseFields(String message, char quote) {
        String line = message.strip();
        List<Map.Entry<String, String>> fields = new ArrayList<>();
        int i = line.indexOf(' ') + 1;
        while (i < line.length()) {
            int eq = line.indexOf('=', i);
            if (eq < 0) {
                Assert.fail("no '=' after index " + i + " in " + line);
            }
            String key = line.substring(i, eq);
            i = eq + 1;
            StringBuilder value = new StringBuilder();
            if (i < line.length() && line.charAt(i) == quote) {
                i++;
                boolean closed = false;
                while (i < line.length()) {
                    char c = line.charAt(i++);
                    if (c == '\\' && i < line.length()) {
                        value.append(line.charAt(i++));
                    } else if (c == quote) {
                        closed = true;
                        break;
                    } else {
                        value.append(c);
                    }
                }
                if (!closed) {
                    Assert.fail("value of " + key + " is not closed in " + line);
                }
            } else {
                int end = line.indexOf(", ", i);
                end = end < 0 ? line.length() : end;
                value.append(line, i, end);
                i = end;
            }
            fields.add(Map.entry(key, value.toString()));
            if (i < line.length()) {
                if (!line.startsWith(", ", i)) {
                    Assert.fail("expected ', ' after the value of " + key + " at index " + i + " in " + line);
                }
                i += 2;
            }
        }
        return fields;
    }

    private static String log(Map<String, String> config, Event event) {
        return log(config, prov -> prov.logEvent(event));
    }

    private static String log(Map<String, String> config, AdminEvent adminEvent, boolean includeRepresentation) {
        return log(config, prov -> prov.logAdminEvent(adminEvent, includeRepresentation));
    }

    private static String log(Map<String, String> config, Consumer<JBossLoggingEventListenerProvider> action) {
        KeycloakSession session = createSession(config);
        Logger logger = Logger.getLogger("org.keycloak.events");
        StringWriter sw = new StringWriter();
        WriterHandler handler = new WriterHandler();
        handler.setWriter(sw);
        handler.setLevel(Level.ALL);
        handler.setAutoFlush(true);
        handler.setFormatter(new PatternFormatter("%p %m%n"));
        logger.addHandler(handler);
        try {
            JBossLoggingEventListenerProvider prov = (JBossLoggingEventListenerProvider) session.getProvider(
                    EventListenerProvider.class, JBossLoggingEventListenerProviderFactory.ID);
            action.accept(prov);
            return sw.toString();
        } finally {
            logger.removeHandler(handler);
        }
    }

    private static KeycloakSession createSession(Map<String, String> config) {
        HttpRequest httpRequest = new HttpRequestImpl(MockHttpRequest.create("GET", URI.create("https://keycloak.org/"), URI.create("https://keycloak.org")));
        Profile.defaults();
        CryptoIntegration.init(CryptoProvider.class.getClassLoader());
        Config.init(new Config.ConfigProvider() {
            @Override
            public String getProvider(String spi) {
                return null;
            }

            @Override
            public String getDefaultProvider(String spi) {
                return null;
            }

            @Override
            public Config.Scope scope(String... scope) {
                if (scope.length == 2 && "eventsListener".equals(scope[0]) && JBossLoggingEventListenerProviderFactory.ID.equals(scope[1])) {
                    return ScopeUtil.createScope(config);
                }
                return ScopeUtil.createScope(new HashMap<>());
            }
        });
        ResteasyKeycloakSessionFactory sessionFactory = new ResteasyKeycloakSessionFactory();
        sessionFactory.init();
        KeycloakSession session = new ResteasyKeycloakSession(sessionFactory);
        session.getContext().setHttpRequest(httpRequest);
        return session;
    }
}
