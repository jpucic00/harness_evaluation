package org.keycloak.storage;

import java.lang.reflect.InvocationHandler;
import java.lang.reflect.Method;
import java.lang.reflect.Proxy;
import java.util.ArrayList;
import java.util.Collection;
import java.util.Collections;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.Set;
import java.util.concurrent.CompletableFuture;
import java.util.function.Consumer;
import java.util.stream.Stream;

import org.keycloak.cluster.ClusterEvent;
import org.keycloak.cluster.ClusterProvider;
import org.keycloak.cluster.ExecutionResult;
import org.keycloak.common.util.Time;
import org.keycloak.component.ComponentModel;
import org.keycloak.models.KeycloakContext;
import org.keycloak.models.KeycloakSession;
import org.keycloak.models.KeycloakSessionFactory;
import org.keycloak.models.KeycloakTransaction;
import org.keycloak.models.KeycloakTransactionManager;
import org.keycloak.models.RealmModel;
import org.keycloak.models.RealmProvider;
import org.keycloak.models.UserProvider;
import org.keycloak.models.utils.KeycloakModelUtils;
import org.keycloak.provider.ProviderEvent;
import org.keycloak.provider.ProviderEventListener;
import org.keycloak.storage.UserStorageProviderModel.SyncMode;
import org.keycloak.storage.user.ImportSynchronization;
import org.keycloak.storage.user.SynchronizationResult;
import org.keycloak.timer.ScheduledTask;
import org.keycloak.timer.TimerProvider;

import org.junit.Assert;
import org.junit.Test;

/**
 * Periodic user storage sync tasks of a realm that no longer exists must not stay scheduled:
 * the task cancels itself on its next run, removal notifications (local and cluster) for a
 * provider of a removed realm cancel the provider's tasks, and a committed realm deletion
 * cancels the tasks of all of the realm's providers.
 */
public class UserStorageSyncOrphanedRealmTest {

    private static final String REALM = "realm-a";
    private static final String OTHER_REALM = "realm-b";
    private static final String UNRELATED_REALM = "realm-c";

    @Test
    public void orphanedChangedSyncTaskCancelsItself() {
        Node node = new Node();
        UserStorageProviderModel provider = provider("ldap-a", REALM);
        UserStorageProviderModel unrelated = provider("ldap-c", UNRELATED_REALM);
        node.addRealm(REALM, provider);
        node.addRealm(UNRELATED_REALM, unrelated);

        UserStorageSyncTask task = new UserStorageSyncTask(provider, SyncMode.CHANGED);
        UserStorageSyncTask unrelatedTask = new UserStorageSyncTask(unrelated, SyncMode.CHANGED);
        node.timer.provider.scheduleTask(task, 30_000L);
        node.timer.provider.scheduleTask(unrelatedTask, 30_000L);

        // The realm and its provider exist and the last sync is recent: the task stays scheduled.
        node.tick(task);
        Assert.assertTrue("task cancelled although its realm exists", node.timer.isScheduled(task.getTaskName()));
        Assert.assertTrue(node.timer.cancelled.isEmpty());

        node.realms.remove(REALM);
        int scheduledBefore = node.timer.scheduled.size();
        node.tick(task);

        Assert.assertFalse("sync task of a removed realm is still scheduled", node.timer.isScheduled(task.getTaskName()));
        Assert.assertTrue("task of another realm was cancelled", node.timer.isScheduled(unrelatedTask.getTaskName()));
        Assert.assertEquals("a task was scheduled again", scheduledBefore, node.timer.scheduled.size());
    }

    @Test
    public void orphanedFullSyncTaskCancelsItself() {
        Node node = new Node();
        UserStorageProviderModel removedComponent = provider("ldap-a", REALM);
        UserStorageProviderModel provider = provider("ldap-b", OTHER_REALM);
        UserStorageProviderModel unrelated = provider("ldap-c", UNRELATED_REALM);
        node.addRealm(REALM);
        node.addRealm(OTHER_REALM, provider);
        node.addRealm(UNRELATED_REALM, unrelated);

        UserStorageSyncTask componentTask = new UserStorageSyncTask(removedComponent, SyncMode.FULL);
        UserStorageSyncTask task = new UserStorageSyncTask(provider, SyncMode.FULL);
        UserStorageSyncTask unrelatedTask = new UserStorageSyncTask(unrelated, SyncMode.FULL);
        node.timer.provider.scheduleTask(componentTask, 60_000L);
        node.timer.provider.scheduleTask(task, 60_000L);
        node.timer.provider.scheduleTask(unrelatedTask, 60_000L);

        // The realm exists but the provider component is gone: the task cancels itself.
        node.tick(componentTask);
        Assert.assertFalse(node.timer.isScheduled(componentTask.getTaskName()));
        Assert.assertTrue(node.timer.isScheduled(task.getTaskName()));

        node.realms.remove(OTHER_REALM);
        node.tick(task);

        Assert.assertFalse("sync task of a removed realm is still scheduled", node.timer.isScheduled(task.getTaskName()));
        Assert.assertTrue("task of another realm was cancelled", node.timer.isScheduled(unrelatedTask.getTaskName()));
    }

    @Test
    public void clusterRemovalForMissingRealmCancelsLocalTasks() {
        Node node = new Node();
        UserStorageProviderModel provider = provider("ldap-a", REALM);
        UserStorageProviderModel existing = provider("ldap-b", OTHER_REALM);
        UserStorageProviderModel unrelated = provider("ldap-c", UNRELATED_REALM);
        node.addRealm(OTHER_REALM, existing);
        node.addRealm(UNRELATED_REALM, unrelated);
        node.scheduleBoth(provider);
        node.scheduleBoth(existing);
        node.scheduleBoth(unrelated);
        UserStorageEventListener listener = new UserStorageEventListener(node.factory);

        // Removal of a provider whose realm still exists cancels its tasks.
        listener.eventReceived(UserStorageProviderClusterEvent.createEvent(true, OTHER_REALM, existing));
        node.assertBothCancelled(existing);

        // The realm of the removed provider is already gone on this node.
        listener.eventReceived(UserStorageProviderClusterEvent.createEvent(true, REALM, provider));

        node.assertBothCancelled(provider);
        node.assertBothScheduled(unrelated);
        Assert.assertTrue("a received cluster event was sent to the cluster again", node.cluster.events.isEmpty());
    }

    @Test
    public void localRemovalForMissingRealmCancelsTasks() {
        Node node = new Node();
        UserStorageProviderModel provider = provider("ldap-a", REALM);
        UserStorageProviderModel existing = provider("ldap-b", OTHER_REALM);
        UserStorageProviderModel unrelated = provider("ldap-c", UNRELATED_REALM);
        RealmModel removedRealm = node.addRealm(REALM, provider);
        RealmModel existingRealm = node.addRealm(OTHER_REALM, existing);
        node.addRealm(UNRELATED_REALM, unrelated);
        node.scheduleBoth(provider);
        node.scheduleBoth(existing);
        node.scheduleBoth(unrelated);
        UserStorageEventListener listener = new UserStorageEventListener(node.factory);

        listener.onEvent(new StoreSyncEvent(node.newSession(), existingRealm, existing, true));
        node.assertBothCancelled(existing);

        node.realms.remove(REALM);
        listener.onEvent(new StoreSyncEvent(node.newSession(), removedRealm, provider, true));

        node.assertBothCancelled(provider);
        node.assertBothScheduled(unrelated);
    }

    @Test
    public void localRemovalForMissingRealmNotifiesCluster() {
        Node node = new Node();
        UserStorageProviderModel provider = provider("ldap-a", REALM);
        UserStorageProviderModel existing = provider("ldap-b", OTHER_REALM);
        RealmModel removedRealm = node.addRealm(REALM, provider);
        RealmModel existingRealm = node.addRealm(OTHER_REALM, existing);
        UserStorageEventListener listener = new UserStorageEventListener(node.factory);

        listener.onEvent(new StoreSyncEvent(node.newSession(), existingRealm, existing, true));
        node.assertRemovalSentToCluster(OTHER_REALM, existing);

        node.cluster.events.clear();
        node.realms.remove(REALM);
        listener.onEvent(new StoreSyncEvent(node.newSession(), removedRealm, provider, true));

        node.assertRemovalSentToCluster(REALM, provider);
    }

    @Test
    public void realmRemovalCancelsSyncTasksAfterCommit() {
        Node node = new Node();
        UserStorageProviderModel first = provider("ldap-a", REALM);
        UserStorageProviderModel second = provider("ldap-b", REALM);
        UserStorageProviderModel removedComponent = provider("ldap-x", OTHER_REALM);
        UserStorageProviderModel unrelated = provider("ldap-c", UNRELATED_REALM);
        RealmModel realm = node.addRealm(REALM, first, second);
        RealmModel otherRealm = node.addRealm(OTHER_REALM, removedComponent);
        node.addRealm(UNRELATED_REALM, unrelated);
        node.scheduleBoth(first);
        node.scheduleBoth(second);
        node.scheduleBoth(removedComponent);
        node.scheduleBoth(unrelated);
        node.listeners.add(new UserStorageEventListener(node.factory));

        // Removing a provider of an existing realm cancels its tasks once the removal commits.
        node.inTransaction(manager -> manager.preRemove(otherRealm, removedComponent), true);
        node.assertBothCancelled(removedComponent);
        node.assertRemovalSentToCluster(OTHER_REALM, removedComponent);
        node.cluster.events.clear();

        // A realm deletion that is rolled back cancels nothing.
        node.inTransaction(manager -> manager.preRemove(realm), false);
        node.assertBothScheduled(first);
        node.assertBothScheduled(second);
        Assert.assertTrue("a rolled back realm deletion notified the cluster: " + node.cluster.events, node.cluster.events.isEmpty());

        // The realm deletion commits: the realm is removed after preRemove, in the same transaction.
        node.inTransaction(manager -> {
            manager.preRemove(realm);
            node.realms.remove(REALM);
        }, true);

        node.assertBothCancelled(first);
        node.assertBothCancelled(second);
        node.assertBothScheduled(unrelated);
        node.assertRemovalSentToCluster(REALM, first);
        node.assertRemovalSentToCluster(REALM, second);
    }

    private static UserStorageProviderModel provider(String id, String realmId) {
        UserStorageProviderModel provider = new UserStorageProviderModel();
        provider.setId(id);
        provider.setParentId(realmId);
        provider.setName(id + "-name");
        provider.setProviderId("ldap");
        provider.setImportEnabled(true);
        provider.setFullSyncPeriod(60);
        provider.setChangedSyncPeriod(30);
        provider.setLastSync(Time.currentTime());
        return provider;
    }

    /**
     * One cluster node: its realms (database), timer, cluster provider and provider event listeners,
     * shared by every session the node's session factory creates.
     */
    private static final class Node {

        final Map<String, RealmModel> realms = new HashMap<>();
        final FakeTimer timer = new FakeTimer();
        final FakeCluster cluster = new FakeCluster();
        final List<ProviderEventListener> listeners = new ArrayList<>();
        final Object importingFactory = stub(new Class<?>[] { UserStorageProviderFactory.class, ImportSynchronization.class },
                (proxy, method, args) -> switch (method.getName()) {
                    case "getId" -> "ldap";
                    case "sync", "syncSince" -> SynchronizationResult.ignored();
                    default -> defaultReturn(proxy, method, args);
                });
        final KeycloakSessionFactory factory = stub(KeycloakSessionFactory.class, (proxy, method, args) -> switch (method.getName()) {
            case "create" -> newSession();
            case "getProviderFactory" -> UserStorageProvider.class.equals(args[0]) ? importingFactory : null;
            case "publish" -> {
                for (ProviderEventListener listener : new ArrayList<>(listeners)) {
                    listener.onEvent((ProviderEvent) args[0]);
                }
                yield null;
            }
            default -> defaultReturn(proxy, method, args);
        });

        RealmModel addRealm(String id, ComponentModel... components) {
            List<ComponentModel> list = List.of(components);
            RealmModel realm = stub(RealmModel.class, (proxy, method, args) -> switch (method.getName()) {
                case "getId" -> id;
                case "getName" -> id + "-name";
                case "getComponent" -> list.stream().filter(c -> c.getId().equals(args[0])).findFirst().orElse(null);
                case "getComponentsStream" -> list.stream()
                        .filter(c -> args == null || args.length < 1 || args[0] == null || args[0].equals(c.getParentId()))
                        .filter(c -> args == null || args.length < 2 || args[1] == null || args[1].equals(c.getProviderType()));
                default -> fallback(proxy, method, args);
            });
            realms.put(id, realm);
            return realm;
        }

        void scheduleBoth(UserStorageProviderModel provider) {
            timer.provider.scheduleTask(new UserStorageSyncTask(provider, SyncMode.FULL), 60_000L);
            timer.provider.scheduleTask(new UserStorageSyncTask(provider, SyncMode.CHANGED), 30_000L);
        }

        void assertBothCancelled(UserStorageProviderModel provider) {
            for (SyncMode mode : SyncMode.values()) {
                String name = new UserStorageSyncTask(provider, mode).getTaskName();
                Assert.assertFalse(mode + " sync task of " + provider.getId() + " is still scheduled", timer.isScheduled(name));
            }
        }

        void assertBothScheduled(UserStorageProviderModel provider) {
            for (SyncMode mode : SyncMode.values()) {
                String name = new UserStorageSyncTask(provider, mode).getTaskName();
                Assert.assertTrue(mode + " sync task of " + provider.getId() + " was cancelled", timer.isScheduled(name));
            }
        }

        void assertRemovalSentToCluster(String realmId, UserStorageProviderModel provider) {
            boolean sent = cluster.events.stream()
                    .filter(UserStorageProviderClusterEvent.class::isInstance)
                    .map(UserStorageProviderClusterEvent.class::cast)
                    .anyMatch(e -> e.isRemoved() && realmId.equals(e.getRealmId())
                            && e.getStorageProvider() != null && provider.getId().equals(e.getStorageProvider().getId()));
            Assert.assertTrue("no removal event for provider " + provider.getId() + " of realm " + realmId
                    + " was sent to the cluster: " + cluster.events, sent);
        }

        /** Runs the task the way the timer does: in its own transaction, failures are logged and dropped. */
        void tick(ScheduledTask task) {
            try {
                KeycloakModelUtils.runJobInTransaction(factory, task);
            } catch (RuntimeException e) {
                // ScheduledTaskRunner logs the failure; the timer keeps the task unless it was cancelled
            }
        }

        /**
         * Runs work against the node's user storage manager (local and external storage are no-ops)
         * in one transaction that commits, or rolls back when {@code commit} is false.
         */
        void inTransaction(Consumer<UserStorageManager> work, boolean commit) {
            KeycloakModelUtils.runJobInTransaction(factory, session -> {
                UserProvider localStorage = stub(UserProvider.class, UserStorageSyncOrphanedRealmTest::defaultReturn);
                UserStorageManager manager = new UserStorageManager(session) {
                    @Override
                    protected UserProvider localStorage() {
                        return localStorage;
                    }

                    @Override
                    protected <T> void consumeEnabledStorageProvidersWithTimeout(RealmModel realm, Class<T> capabilityInterface,
                            Consumer<T> consumer) {
                    }
                };
                work.accept(manager);
                if (!commit) {
                    session.getTransactionManager().setRollbackOnly();
                }
            });
        }

        KeycloakSession newSession() {
            FakeTransactionManager transactionManager = new FakeTransactionManager();
            Map<String, Object> attributes = new HashMap<>();
            RealmModel[] contextRealm = new RealmModel[1];
            KeycloakContext context = stub(KeycloakContext.class, (proxy, method, args) -> switch (method.getName()) {
                case "getRealm" -> contextRealm[0];
                case "setRealm" -> {
                    contextRealm[0] = (RealmModel) args[0];
                    yield null;
                }
                default -> defaultReturn(proxy, method, args);
            });
            RealmProvider realmProvider = stub(RealmProvider.class, (proxy, method, args) -> switch (method.getName()) {
                case "getRealm" -> args != null && args.length == 1 ? realms.get((String) args[0]) : null;
                default -> defaultReturn(proxy, method, args);
            });
            return stub(KeycloakSession.class, (proxy, method, args) -> switch (method.getName()) {
                case "getProvider" -> provider((Class<?>) args[0]);
                case "realms" -> realmProvider;
                case "getContext" -> context;
                case "getKeycloakSessionFactory" -> factory;
                case "getTransactionManager" -> transactionManager.manager;
                case "getAttribute" -> attributes.get((String) args[0]);
                case "setAttribute" -> {
                    attributes.put((String) args[0], args[1]);
                    yield null;
                }
                case "removeAttribute" -> attributes.remove((String) args[0]);
                case "getAttributes" -> attributes;
                case "close" -> {
                    transactionManager.close();
                    yield null;
                }
                default -> defaultReturn(proxy, method, args);
            });
        }

        private Object provider(Class<?> type) {
            if (TimerProvider.class.equals(type)) {
                return timer.provider;
            }
            if (ClusterProvider.class.equals(type)) {
                return cluster.provider;
            }
            return null;
        }
    }

    /**
     * The node's timer. Its {@link TimerProvider} is a proxy, so the class still compiles when the
     * SPI gains methods: default methods run as written, other unknown methods do nothing.
     */
    private static final class FakeTimer {

        final Map<String, Object> tasks = new LinkedHashMap<>();
        final List<String> scheduled = new ArrayList<>();
        final List<String> cancelled = new ArrayList<>();
        final TimerProvider provider = stub(TimerProvider.class, (proxy, method, args) -> {
            if (method.isDefault()) {
                return InvocationHandler.invokeDefault(proxy, method, args);
            }
            return switch (method.getName()) {
                case "schedule", "scheduleTask" -> {
                    add((String) args[args.length - 1], args[0]);
                    yield null;
                }
                case "cancelTask" -> cancel((String) args[0]);
                case "getTasks" -> contexts();
                default -> defaultReturn(proxy, method, args);
            };
        });

        boolean isScheduled(String taskName) {
            return tasks.containsKey(taskName);
        }

        private void add(String taskName, Object task) {
            tasks.put(taskName, task);
            scheduled.add(taskName);
        }

        private TimerProvider.TimerTaskContext cancel(String taskName) {
            cancelled.add(taskName);
            Object task = tasks.remove(taskName);
            return task == null ? null : context();
        }

        private Map<String, TimerProvider.TimerTaskContext> contexts() {
            Map<String, TimerProvider.TimerTaskContext> contexts = new LinkedHashMap<>();
            tasks.keySet().forEach(name -> contexts.put(name, context()));
            return contexts;
        }

        private static TimerProvider.TimerTaskContext context() {
            return new TimerProvider.TimerTaskContext() {
                @Override
                public Runnable getRunnable() {
                    return () -> { };
                }

                @Override
                public long getStartTimeMillis() {
                    return 0L;
                }

                @Override
                public long getIntervalMillis() {
                    return 0L;
                }
            };
        }
    }

    /** The node's cluster provider (a proxy, like the timer): records the events sent to the other nodes. */
    private static final class FakeCluster {

        final List<ClusterEvent> events = new ArrayList<>();
        final ClusterProvider provider = stub(ClusterProvider.class, (proxy, method, args) -> switch (method.getName()) {
            case "executeIfNotExecuted" -> ExecutionResult.notExecuted();
            case "executeIfNotExecutedAsync" -> CompletableFuture.completedFuture(false);
            case "notify" -> {
                if (args[1] instanceof Collection<?> sent) {
                    sent.forEach(event -> events.add((ClusterEvent) event));
                } else {
                    events.add((ClusterEvent) args[1]);
                }
                yield null;
            }
            default -> fallback(proxy, method, args);
        });
    }

    /**
     * Commits (or rolls back) the enlisted transactions when the session closes, like the real session.
     * The {@link KeycloakTransactionManager} is a proxy, like the timer.
     */
    private static final class FakeTransactionManager {

        private final List<KeycloakTransaction> prepare = new ArrayList<>();
        private final List<KeycloakTransaction> main = new ArrayList<>();
        private final List<KeycloakTransaction> afterCompletion = new ArrayList<>();
        private boolean active;
        private boolean rollbackOnly;
        final KeycloakTransactionManager manager = stub(KeycloakTransactionManager.class, (proxy, method, args) -> switch (method.getName()) {
            case "getJTAPolicy" -> KeycloakTransactionManager.JTAPolicy.REQUIRES_NEW;
            case "enlist" -> add(main, args[0]);
            case "enlistAfterCompletion" -> add(afterCompletion, args[0]);
            case "enlistPrepare" -> add(prepare, args[0]);
            case "begin" -> begin();
            case "commit" -> finish(true);
            case "rollback" -> finish(false);
            case "setRollbackOnly" -> setRollbackOnly();
            case "getRollbackOnly" -> rollbackOnly;
            case "isActive" -> active;
            default -> fallback(proxy, method, args);
        });

        private Object add(List<KeycloakTransaction> list, Object enlisted) {
            KeycloakTransaction transaction = (KeycloakTransaction) enlisted;
            if (active && !transaction.isActive()) {
                transaction.begin();
            }
            list.add(transaction);
            return null;
        }

        private Object begin() {
            active = true;
            return null;
        }

        private Object setRollbackOnly() {
            rollbackOnly = true;
            return null;
        }

        void close() {
            if (active) {
                finish(!rollbackOnly);
            }
        }

        private Object finish(boolean commit) {
            active = false;
            List<KeycloakTransaction> all = new ArrayList<>(prepare);
            all.addAll(main);
            all.addAll(afterCompletion);
            prepare.clear();
            main.clear();
            afterCompletion.clear();
            for (KeycloakTransaction transaction : all) {
                if (commit) {
                    transaction.commit();
                } else {
                    transaction.rollback();
                }
            }
            return null;
        }
    }

    private static <T> T stub(Class<T> type, InvocationHandler handler) {
        return type.cast(stub(new Class<?>[] { type }, handler));
    }

    private static Object stub(Class<?>[] types, InvocationHandler handler) {
        return Proxy.newProxyInstance(UserStorageSyncOrphanedRealmTest.class.getClassLoader(), types, handler);
    }

    /** Runs a default interface method as written, else returns the type's empty value. */
    private static Object fallback(Object proxy, Method method, Object[] args) throws Throwable {
        if (method.isDefault()) {
            return InvocationHandler.invokeDefault(proxy, method, args);
        }
        return defaultReturn(proxy, method, args);
    }

    private static Object defaultReturn(Object proxy, Method method, Object[] args) {
        switch (method.getName()) {
            case "equals":
                return args != null && args.length == 1 && proxy == args[0];
            case "hashCode":
                return System.identityHashCode(proxy);
            case "toString":
                return proxy.getClass().getInterfaces()[0].getSimpleName() + "@" + System.identityHashCode(proxy);
            default:
                break;
        }
        Class<?> type = method.getReturnType();
        if (type == void.class) {
            return null;
        }
        if (type == boolean.class) {
            return false;
        }
        if (type == int.class) {
            return 0;
        }
        if (type == long.class) {
            return 0L;
        }
        if (type == double.class) {
            return 0d;
        }
        if (type == float.class) {
            return 0f;
        }
        if (type == short.class) {
            return (short) 0;
        }
        if (type == byte.class) {
            return (byte) 0;
        }
        if (type == char.class) {
            return (char) 0;
        }
        if (Stream.class.equals(type)) {
            return Stream.empty();
        }
        if (Optional.class.equals(type)) {
            return Optional.empty();
        }
        if (type.isAssignableFrom(List.class)) {
            return Collections.emptyList();
        }
        if (type.isAssignableFrom(Set.class)) {
            return Collections.emptySet();
        }
        if (type.isAssignableFrom(Map.class)) {
            return Collections.emptyMap();
        }
        return null;
    }
}
