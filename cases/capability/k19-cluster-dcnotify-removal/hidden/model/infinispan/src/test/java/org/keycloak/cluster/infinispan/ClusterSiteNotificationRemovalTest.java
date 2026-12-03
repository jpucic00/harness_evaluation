package org.keycloak.cluster.infinispan;

import java.lang.reflect.Constructor;
import java.lang.reflect.Field;
import java.lang.reflect.InvocationHandler;
import java.lang.reflect.Method;
import java.lang.reflect.Modifier;
import java.lang.reflect.Proxy;
import java.lang.reflect.RecordComponent;
import java.time.Duration;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.TreeSet;
import java.util.concurrent.CopyOnWriteArrayList;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import java.util.stream.Collectors;

import org.keycloak.cluster.ClusterEvent;
import org.keycloak.cluster.ClusterProvider;
import org.keycloak.connections.infinispan.InfinispanConnectionProvider;
import org.keycloak.connections.infinispan.NodeInfo;
import org.keycloak.marshalling.KeycloakModelSchema;
import org.keycloak.marshalling.Marshalling;
import org.keycloak.models.KeycloakSession;
import org.keycloak.models.cache.infinispan.ClearCacheEvent;
import org.keycloak.models.cache.infinispan.events.CacheKeyInvalidatedEvent;
import org.keycloak.models.sessions.infinispan.InfinispanAuthenticationSessionProvider;
import org.keycloak.models.sessions.infinispan.events.RealmRemovedSessionEvent;
import org.keycloak.models.sessions.infinispan.events.SessionClusterEvent;
import org.keycloak.models.sessions.infinispan.remote.RemoteInfinispanAuthenticationSessionProvider;
import org.keycloak.sessions.AuthenticationSessionProvider;

import org.infinispan.Cache;
import org.infinispan.commons.marshall.Marshaller;
import org.infinispan.configuration.cache.ConfigurationBuilder;
import org.infinispan.configuration.global.GlobalConfigurationBuilder;
import org.infinispan.factories.GlobalComponentRegistry;
import org.infinispan.factories.KnownComponentNames;
import org.infinispan.manager.DefaultCacheManager;
import org.infinispan.protostream.descriptors.Descriptor;
import org.infinispan.protostream.descriptors.FieldDescriptor;
import org.infinispan.protostream.descriptors.FileDescriptor;
import org.junit.Assert;
import org.junit.Test;

/**
 * Removal of the cross-site notification API (site-filtered notify, auth-note updates for sessions on
 * other sites) with wire compatibility of the ProtoStream schema, and the notification behaviour that must
 * stay as it is.
 */
public class ClusterSiteNotificationRemovalTest {

    private static final String TASK = "k19-task";
    private static final String WORK = "k19-work";

    // ---------------------------------------------------------------- notify API

    @Test
    public void notifyApiHasOnlyAllSiteVariants() throws Exception {
        Assert.assertFalse("ClusterProvider.DCNotify must be removed", classExists("org.keycloak.cluster.ClusterProvider$DCNotify"));
        for (Class<?> nested : ClusterProvider.class.getDeclaredClasses()) {
            Assert.assertNotEquals("ClusterProvider must not declare DCNotify", "DCNotify", nested.getSimpleName());
        }

        List<Method> notifyMethods = Arrays.stream(ClusterProvider.class.getMethods())
                .filter(m -> m.getName().equals("notify"))
                .filter(m -> m.getDeclaringClass() == ClusterProvider.class)
                .collect(Collectors.toList());
        Set<String> signatures = notifyMethods.stream().map(ClusterSiteNotificationRemovalTest::signature).collect(Collectors.toCollection(TreeSet::new));
        Assert.assertEquals("ClusterProvider must offer exactly the single-event and the batch notify",
                new TreeSet<>(List.of("notify(String,ClusterEvent,boolean)", "notify(String,Collection,boolean)")), signatures);
        for (Method m : notifyMethods) {
            Assert.assertFalse(signature(m) + " must not be a default method", m.isDefault());
            Assert.assertTrue(signature(m) + " must be abstract", Modifier.isAbstract(m.getModifiers()));
        }

        for (Class<?> impl : List.of(InfinispanClusterProvider.class, DatabaseAwareClusterProvider.class,
                org.keycloak.cluster.infinispan.remote.RemoteInfinispanClusterProvider.class)) {
            for (Method m : impl.getDeclaredMethods()) {
                if (m.getName().equals("notify")) {
                    Assert.assertEquals(impl.getSimpleName() + " still declares " + signature(m), 3, m.getParameterCount());
                }
            }
        }

        // Unchanged behaviour: the database-aware provider forwards every notification to its delegate and
        // persists it for the other clusters, for single events and batches, whatever ignoreSender is.
        CacheKeyInvalidatedEvent event = new CacheKeyInvalidatedEvent("key-1");
        List<ClusterEvent> batch = List.of(event, ClearCacheEvent.getInstance());
        for (boolean ignoreSender : new boolean[]{true, false}) {
            assertPersisted("single event, ignoreSender=" + ignoreSender,
                    db -> db.notify(TASK, event, ignoreSender), List.of(event), "notify(String,ClusterEvent,boolean)", ignoreSender);
            assertPersisted("batch, ignoreSender=" + ignoreSender,
                    db -> db.notify(TASK, batch, ignoreSender), batch, "notify(String,Collection,boolean)", ignoreSender);
        }
    }

    // ---------------------------------------------------------------- auth note updates

    @Test
    public void authNoteUpdateForRemoteSessionsIsRemoved() throws Exception {
        for (Class<?> type : List.of(AuthenticationSessionProvider.class, InfinispanAuthenticationSessionProvider.class,
                RemoteInfinispanAuthenticationSessionProvider.class)) {
            Set<Method> methods = new HashSet<>(Arrays.asList(type.getMethods()));
            methods.addAll(Arrays.asList(type.getDeclaredMethods()));
            for (Method m : methods) {
                Assert.assertNotEquals(type.getSimpleName() + " still has " + signature(m), "updateNonlocalSessionAuthNotes", m.getName());
            }
        }
        Assert.assertFalse("the auth note update cluster event must be removed",
                classExists("org.keycloak.models.cache.infinispan.events.AuthenticationSessionAuthNoteUpdateEvent"));
        String schema = schemaText();
        Assert.assertFalse("the generated schema still defines the auth note update event",
                Pattern.compile("\\bmessage\\s+AuthenticationSessionAuthNoteUpdateEvent\\b").matcher(schema).find());
    }

    // ---------------------------------------------------------------- wrapper event

    @Test
    public void wrapperEventDropsSiteFieldsAndStillDelivers() throws Exception {
        Assert.assertFalse("the site filter type must be removed", classExists("org.keycloak.cluster.infinispan.WrapperClusterEvent$SiteFilter"));
        String schema = schemaText();
        Assert.assertFalse("the generated schema still defines the site filter enum",
                Pattern.compile("\\benum\\s+(?:WrapperClusterEvent\\.)?SiteFilter\\b").matcher(schema).find());

        Descriptor wrapper = message(schema, "WrapperClusterEvent");
        Map<Integer, String> fields = fields(wrapper);
        Map<Integer, String> expected = new HashMap<>();
        expected.put(1, "eventKey");
        expected.put(2, "senderAddress");
        expected.put(5, "eventPS");
        Assert.assertEquals("WrapperClusterEvent must keep the numbers of its remaining fields and lose fields 3 and 4", expected, fields);
        Reserved reserved = reserved(schema, "WrapperClusterEvent");
        Assert.assertTrue("WrapperClusterEvent must reserve field numbers 3 and 4, reserved: " + reserved.numbers,
                reserved.numbers.containsAll(List.of(3, 4)));
        Assert.assertTrue("WrapperClusterEvent must reserve the names senderSite and siteFilter, reserved: " + reserved.names,
                reserved.names.containsAll(List.of("senderSite", "siteFilter")));

        // Unchanged behaviour: every node receives a notification except the sender when ignoreSender is set,
        // also for events that were marshalled (written by another node or read back from the database).
        try (DefaultCacheManager cacheManager = cacheManager()) {
            Cache<String, Object> cache = cacheManager.getCache(WORK);
            Marshaller marshaller = userMarshaller(cacheManager);
            ExecutorService executor = Executors.newSingleThreadExecutor();
            try {
                InfinispanClusterProvider nodeA = new InfinispanClusterProvider(0, nodeInfo("node-a", "cluster-a"), cache, executor, 100);
                InfinispanClusterProvider nodeB = new InfinispanClusterProvider(0, nodeInfo("node-b", "cluster-a"), cache, executor, 100);
                cache.addListener(nodeA.new CacheEntryListener());
                cache.addListener(nodeB.new CacheEntryListener());
                List<ClusterEvent> atA = new CopyOnWriteArrayList<>();
                List<ClusterEvent> atB = new CopyOnWriteArrayList<>();
                nodeA.registerListener(TASK, atA::add);
                nodeB.registerListener(TASK, atB::add);

                CacheKeyInvalidatedEvent first = new CacheKeyInvalidatedEvent("key-1");
                nodeA.notify(TASK, first, true);
                Assert.assertEquals("the sender must not receive its own event with ignoreSender", List.of(), atA);
                Assert.assertEquals("the other node must receive the event", List.of(first), atB);
                WrapperClusterEvent sentOnce = wrappers(cache).get(0);

                atA.clear();
                atB.clear();
                List<ClusterEvent> batch = List.of(first, ClearCacheEvent.getInstance());
                nodeA.notify(TASK, batch, false);
                Assert.assertEquals("without ignoreSender the sender receives the batch too", batch, atA);
                Assert.assertEquals("without ignoreSender the other node receives the batch", batch, atB);
                WrapperClusterEvent sentBatch = wrappers(cache).stream()
                        .filter(w -> w.getDelegateEvents().size() == 2).findFirst().orElseThrow();

                WrapperClusterEvent onceCopy = roundTrip(marshaller, sentOnce);
                WrapperClusterEvent batchCopy = roundTrip(marshaller, sentBatch);
                Assert.assertEquals(TASK, onceCopy.getEventKey());
                Assert.assertEquals(List.of(first), List.copyOf(onceCopy.getDelegateEvents()));
                Assert.assertEquals(TASK, batchCopy.getEventKey());
                Assert.assertEquals(batch, List.copyOf(batchCopy.getDelegateEvents()));

                atA.clear();
                atB.clear();
                cache.put("k19-replayed-once", onceCopy);
                Assert.assertEquals("a replayed event must still be dropped by its sender", List.of(), atA);
                Assert.assertEquals("a replayed event must reach the other node", List.of(first), atB);

                atA.clear();
                atB.clear();
                cache.put("k19-replayed-batch", batchCopy);
                Assert.assertEquals(batch, atA);
                Assert.assertEquals(batch, atB);
            } finally {
                executor.shutdownNow();
            }
        }
    }

    // ---------------------------------------------------------------- session cluster events

    @Test
    public void sessionEventsDropSiteIdAndKeepWireCompatibility() throws Exception {
        for (Method m : RealmRemovedSessionEvent.class.getMethods()) {
            Assert.assertNotEquals("session cluster events must not expose a site id", "getSiteId", m.getName());
        }
        for (Method m : SessionClusterEvent.class.getDeclaredMethods()) {
            Assert.assertFalse("SessionClusterEvent still declares " + m.getName(), m.getName().toLowerCase().contains("siteid"));
        }

        String schema = schemaText();
        FileDescriptor file = KeycloakModelSchema.parseProtoSchema(schema);
        List<String> sessionEvents = new ArrayList<>();
        for (Descriptor d : file.getMessageTypes()) {
            Map<Integer, String> f = fields(d);
            if (!"realmId".equals(f.get(1)) || !"eventKey".equals(f.get(2)) || !"nodeId".equals(f.get(5))) {
                continue;
            }
            Reserved reserved = reserved(schema, d.getName());
            if (!reserved.names.contains("resendingEvent")) {
                continue;
            }
            sessionEvents.add(d.getName());
            Assert.assertFalse(d.getName() + " still has field 4: " + f, f.containsKey(4));
            Assert.assertFalse(d.getName() + " still has a siteId field: " + f, f.containsValue("siteId"));
            Assert.assertTrue(d.getName() + " must reserve field numbers 3 and 4, reserved: " + reserved.numbers,
                    reserved.numbers.containsAll(List.of(3, 4)));
            Assert.assertTrue(d.getName() + " must reserve the names resendingEvent and siteId, reserved: " + reserved.names,
                    reserved.names.containsAll(List.of("resendingEvent", "siteId")));
        }
        Assert.assertTrue("session cluster events not found in the generated schema: " + sessionEvents,
                sessionEvents.contains("RealmRemovedSessionEvent") && sessionEvents.size() >= 3);

        // Unchanged behaviour: realm, event key and node survive marshalling.
        KeycloakSession session = sessionWithNode(nodeInfo("node-a", "cluster-a"));
        RealmRemovedSessionEvent event = SessionClusterEvent.createEvent(RealmRemovedSessionEvent.class, "k19-event", session, "realm-1");
        Assert.assertEquals("node-a", event.getNodeId());
        try (DefaultCacheManager cacheManager = cacheManager()) {
            Marshaller marshaller = userMarshaller(cacheManager);
            Object copy = marshaller.objectFromByteBuffer(marshaller.objectToByteBuffer(event));
            Assert.assertTrue(copy instanceof RealmRemovedSessionEvent);
            RealmRemovedSessionEvent restored = (RealmRemovedSessionEvent) copy;
            Assert.assertEquals("realm-1", restored.getRealmId());
            Assert.assertEquals("k19-event", restored.getEventKey());
            Assert.assertEquals("node-a", restored.getNodeId());
        }
    }

    // ---------------------------------------------------------------- type ids

    @Test
    public void removedTypeIdsStayTaken() throws Exception {
        Map<String, Integer> constants = new HashMap<>();
        for (Field f : Marshalling.class.getDeclaredFields()) {
            int mod = f.getModifiers();
            if (f.getType() == int.class && Modifier.isStatic(mod) && Modifier.isFinal(mod) && Modifier.isPublic(mod)) {
                constants.put(f.getName(), f.getInt(null));
            }
        }
        Assert.assertEquals("the removed site filter type keeps its ID constant", Integer.valueOf(65544), constants.get("WRAPPED_CLUSTER_EVENT_SITE_FILTER"));
        Assert.assertEquals("the removed auth note update event keeps its ID constant", Integer.valueOf(65574), constants.get("AUTHENTICATION_SESSION_AUTH_NOTE_UPDATE_EVENT"));
        Assert.assertEquals(Integer.valueOf(65543), constants.get("WRAPPED_CLUSTER_EVENT"));
        Map<Integer, String> byValue = new HashMap<>();
        for (Map.Entry<String, Integer> e : constants.entrySet()) {
            String other = byValue.put(e.getValue(), e.getKey());
            Assert.assertNull("type ID " + e.getValue() + " is used by " + other + " and " + e.getKey(), other);
        }

        String schema = schemaText();
        for (int removed : new int[]{65544, 65574}) {
            Assert.assertFalse("no type in the generated schema may use the removed type ID " + removed,
                    Pattern.compile("@TypeId\\(\\s*" + removed + "\\s*\\)").matcher(schema).find());
        }
        Assert.assertTrue("WrapperClusterEvent keeps its type ID",
                Pattern.compile("@TypeId\\(\\s*65543\\s*\\)").matcher(schema).find());
    }

    // ---------------------------------------------------------------- helpers

    private interface Notification {
        void send(ClusterProvider provider);
    }

    private static final class PersistAttempt extends RuntimeException {
        PersistAttempt() {
            super("persist attempt", null, false, false);
        }
    }

    private static void assertPersisted(String what, Notification notification, List<ClusterEvent> events,
                                        String delegateSignature, boolean ignoreSender) throws Exception {
        List<String> delegateCalls = new ArrayList<>();
        ClusterProvider delegate = proxy(ClusterProvider.class, (p, m, args) -> {
            if (m.getName().equals("notify")) {
                delegateCalls.add(signature(m) + " ignoreSender=" + args[2]);
            }
            return defaultValue(m, p, args);
        });
        List<Object> marshalled = new ArrayList<>();
        Marshaller marshaller = proxy(Marshaller.class, (p, m, args) -> {
            if (m.getName().equals("objectToByteBuffer")) {
                marshalled.add(args[0]);
                throw new PersistAttempt();
            }
            return defaultValue(m, p, args);
        });
        DatabaseAwareClusterProvider provider = new DatabaseAwareClusterProvider(delegate, null,
                nodeInfo("node-a", "cluster-a"), marshaller, Duration.ofMillis(1));
        try {
            notification.send(provider);
            Assert.fail(what + ": the notification was not persisted for the other clusters");
        } catch (PersistAttempt expected) {
            // the provider tried to store the wrapped event
        }
        Assert.assertEquals(what + ": the delegate must be notified once", List.of(delegateSignature + " ignoreSender=" + ignoreSender), delegateCalls);
        Assert.assertEquals(what, 1, marshalled.size());
        Assert.assertTrue(what + ": persisted " + marshalled.get(0), marshalled.get(0) instanceof WrapperClusterEvent);
        WrapperClusterEvent wrapped = (WrapperClusterEvent) marshalled.get(0);
        Assert.assertEquals(what, TASK, wrapped.getEventKey());
        Assert.assertEquals(what, events, List.copyOf(wrapped.getDelegateEvents()));
    }

    private static DefaultCacheManager cacheManager() {
        GlobalConfigurationBuilder global = new GlobalConfigurationBuilder();
        // Only Keycloak's model schema: the module's test schemas would clash if loaded as services.
        global.serialization().addContextInitializer(KeycloakModelSchema.INSTANCE);
        DefaultCacheManager cacheManager = new DefaultCacheManager(global.build());
        cacheManager.defineConfiguration(WORK, new ConfigurationBuilder().build());
        return cacheManager;
    }

    private static Marshaller userMarshaller(DefaultCacheManager cacheManager) {
        return GlobalComponentRegistry.of(cacheManager).getComponent(Marshaller.class, KnownComponentNames.USER_MARSHALLER);
    }

    private static WrapperClusterEvent roundTrip(Marshaller marshaller, WrapperClusterEvent event) throws Exception {
        Object copy = marshaller.objectFromByteBuffer(marshaller.objectToByteBuffer(event));
        Assert.assertTrue("unmarshalled " + copy, copy instanceof WrapperClusterEvent);
        return (WrapperClusterEvent) copy;
    }

    private static List<WrapperClusterEvent> wrappers(Cache<String, Object> cache) {
        List<WrapperClusterEvent> result = new ArrayList<>();
        for (Object value : cache.values()) {
            if (value instanceof WrapperClusterEvent w) {
                result.add(w);
            }
        }
        Assert.assertFalse("no wrapped event was put into the work cache", result.isEmpty());
        return result;
    }

    /** Builds a NodeInfo by record component name, so the test does not depend on its other components. */
    private static NodeInfo nodeInfo(String nodeName, String clusterName) throws Exception {
        RecordComponent[] components = NodeInfo.class.getRecordComponents();
        Class<?>[] types = new Class<?>[components.length];
        Object[] values = new Object[components.length];
        for (int i = 0; i < components.length; i++) {
            types[i] = components[i].getType();
            switch (components[i].getName()) {
                case "nodeName" -> values[i] = nodeName;
                case "clusterName" -> values[i] = clusterName;
                default -> values[i] = null;
            }
        }
        Constructor<NodeInfo> constructor = NodeInfo.class.getDeclaredConstructor(types);
        return constructor.newInstance(values);
    }

    private static KeycloakSession sessionWithNode(NodeInfo nodeInfo) {
        InfinispanConnectionProvider connections = proxy(InfinispanConnectionProvider.class, (p, m, args) -> {
            if (m.getName().equals("getNodeInfo")) {
                return nodeInfo;
            }
            return defaultValue(m, p, args);
        });
        return proxy(KeycloakSession.class, (p, m, args) -> {
            if (m.getName().equals("getProvider") && args != null && args.length == 1 && args[0] == InfinispanConnectionProvider.class) {
                return connections;
            }
            return defaultValue(m, p, args);
        });
    }

    @SuppressWarnings("unchecked")
    private static <T> T proxy(Class<T> type, InvocationHandler handler) {
        return (T) Proxy.newProxyInstance(ClusterSiteNotificationRemovalTest.class.getClassLoader(), new Class<?>[]{type}, handler);
    }

    private static Object defaultValue(Method m, Object proxy, Object[] args) {
        if (m.getDeclaringClass() == Object.class) {
            switch (m.getName()) {
                case "equals":
                    return proxy == args[0];
                case "hashCode":
                    return System.identityHashCode(proxy);
                default:
                    return "proxy";
            }
        }
        Class<?> r = m.getReturnType();
        if (r == boolean.class) return false;
        if (r == int.class) return 0;
        if (r == long.class) return 0L;
        if (r == short.class) return (short) 0;
        if (r == byte.class) return (byte) 0;
        if (r == char.class) return (char) 0;
        if (r == float.class) return 0f;
        if (r == double.class) return 0d;
        return null;
    }

    private static boolean classExists(String name) {
        try {
            Class.forName(name, false, ClusterSiteNotificationRemovalTest.class.getClassLoader());
            return true;
        } catch (ClassNotFoundException e) {
            return false;
        }
    }

    private static String signature(Method m) {
        return m.getName() + Arrays.stream(m.getParameterTypes()).map(Class::getSimpleName).collect(Collectors.joining(",", "(", ")"));
    }

    private static String schemaText() {
        String schema = KeycloakModelSchema.INSTANCE.getProtoFile();
        Assert.assertNotNull(schema);
        return schema;
    }

    private static Descriptor message(String schema, String name) {
        FileDescriptor file = KeycloakModelSchema.parseProtoSchema(schema);
        return KeycloakModelSchema.findEntity(file, Marshalling.PROTO_SCHEMA_PACKAGE + "." + name)
                .orElseThrow(() -> new AssertionError("message " + name + " not found in the generated schema"));
    }

    private static Map<Integer, String> fields(Descriptor descriptor) {
        Map<Integer, String> fields = new HashMap<>();
        for (FieldDescriptor f : descriptor.getFields()) {
            fields.put(f.getNumber(), f.getName());
        }
        return fields;
    }

    private static final class Reserved {
        final Set<Integer> numbers = new TreeSet<>();
        final Set<String> names = new TreeSet<>();
    }

    private static final Pattern RESERVED = Pattern.compile("(?m)^\\s*(?://\\s*)?reserved\\s+([^;]*);");
    private static final Pattern QUOTED = Pattern.compile("\"([^\"]*)\"");
    private static final Pattern RANGE = Pattern.compile("^(\\d+)(?:\\s+to\\s+(\\d+|max))?$");

    /** Reserved numbers (ranges expanded, "max" capped) and names of one top-level message in the schema text. */
    private static Reserved reserved(String schema, String message) {
        Matcher start = Pattern.compile("\\bmessage\\s+" + Pattern.quote(message) + "\\s*\\{").matcher(schema);
        Assert.assertTrue("message " + message + " not found in the generated schema", start.find());
        int depth = 0;
        int end = -1;
        for (int i = start.end() - 1; i < schema.length(); i++) {
            char c = schema.charAt(i);
            if (c == '{') {
                depth++;
            } else if (c == '}' && --depth == 0) {
                end = i;
                break;
            }
        }
        Assert.assertTrue("unbalanced message " + message, end > 0);
        String block = schema.substring(start.end(), end);
        Reserved reserved = new Reserved();
        Matcher m = RESERVED.matcher(block);
        while (m.find()) {
            String body = m.group(1).trim();
            Matcher quoted = QUOTED.matcher(body);
            boolean anyName = false;
            while (quoted.find()) {
                reserved.names.add(quoted.group(1));
                anyName = true;
            }
            if (anyName) {
                continue;
            }
            for (String part : body.split(",")) {
                Matcher r = RANGE.matcher(part.trim());
                if (!r.matches()) {
                    continue;
                }
                int from = Integer.parseInt(r.group(1));
                int to = r.group(2) == null ? from : "max".equals(r.group(2)) ? from + 64 : Integer.parseInt(r.group(2));
                for (int n = from; n <= to; n++) {
                    reserved.numbers.add(n);
                }
            }
        }
        return reserved;
    }
}
