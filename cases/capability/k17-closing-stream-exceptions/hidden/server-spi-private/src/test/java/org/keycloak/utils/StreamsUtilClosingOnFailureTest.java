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
package org.keycloak.utils;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.Comparator;
import java.util.Iterator;
import java.util.List;
import java.util.PrimitiveIterator;
import java.util.Spliterator;
import java.util.Spliterators;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.function.Consumer;
import java.util.function.DoubleConsumer;
import java.util.function.Function;
import java.util.function.IntConsumer;
import java.util.function.LongConsumer;
import java.util.function.Supplier;
import java.util.stream.Collectors;
import java.util.stream.DoubleStream;
import java.util.stream.IntStream;
import java.util.stream.LongStream;
import java.util.stream.Stream;
import java.util.stream.StreamSupport;

import org.junit.Assert;
import org.junit.Test;

/**
 * Streams returned by {@link StreamsUtil#closing(Stream)} and every stream derived from them must run their close
 * handlers exactly once when a terminal operation (or an iterator or spliterator of the stream) fails, and the
 * original failure must reach the caller. Every method first checks behaviour that already works (normal completion
 * closes exactly once with the plain stream's result, intermediate operations do not close).
 */
public class StreamsUtilClosingOnFailureTest {

    /** A failure from the stream's source, for example a database cursor that breaks while rows are fetched. */
    private static final class SourceFailure extends RuntimeException {
        SourceFailure() {
            super("source failed");
        }
    }

    private static final class SourceError extends Error {
        SourceError() {
            super("source error");
        }
    }

    /** One terminal operation on a closing stream of the source elements 1, 2, 3. */
    private interface Op {
        Object run(Stream<Integer> closingStream);
    }

    private static final class Case {
        final String name;
        final Op op;

        Case(String name, Op op) {
            this.name = name;
            this.op = op;
        }
    }

    private static Case op(String name, Op op) {
        return new Case(name, op);
    }

    private static Stream<Integer> failingSource(Throwable failure, AtomicInteger closes) {
        Spliterator<Integer> spliterator = new Spliterators.AbstractSpliterator<Integer>(Long.MAX_VALUE, Spliterator.ORDERED) {
            @Override
            public boolean tryAdvance(Consumer<? super Integer> action) {
                if (failure instanceof RuntimeException) {
                    throw (RuntimeException) failure;
                }
                throw (Error) failure;
            }
        };
        return StreamSupport.stream(spliterator, false).onClose(closes::incrementAndGet);
    }

    private static Stream<Integer> goodSource(AtomicInteger closes) {
        return Stream.of(1, 2, 3).onClose(closes::incrementAndGet);
    }

    private static String normalize(Object value) {
        if (value instanceof Object[]) {
            return Arrays.deepToString((Object[]) value);
        } else if (value instanceof int[]) {
            return Arrays.toString((int[]) value);
        } else if (value instanceof long[]) {
            return Arrays.toString((long[]) value);
        } else if (value instanceof double[]) {
            return Arrays.toString((double[]) value);
        }
        return String.valueOf(value);
    }

    /**
     * For each case: on a good source the wrapped stream gives the plain stream's result and closes exactly once; on a
     * failing source the original failure propagates and the stream is closed exactly once.
     */
    private static void checkCases(List<Case> cases, Supplier<Throwable> failures) {
        List<String> problems = new ArrayList<>();
        for (Case c : cases) {
            AtomicInteger closes = new AtomicInteger();
            Object expected = normalize(c.op.run(Stream.of(1, 2, 3)));
            try {
                Object actual = normalize(c.op.run(StreamsUtil.closing(goodSource(closes))));
                if (!expected.equals(actual)) {
                    problems.add(c.name + ": result " + actual + " instead of " + expected);
                }
            } catch (Throwable t) {
                problems.add(c.name + ": unexpected " + t + " on a good source");
            }
            if (closes.get() != 1) {
                problems.add(c.name + ": closed " + closes.get() + " times after normal completion");
            }

            closes.set(0);
            Throwable failure = failures.get();
            try {
                c.op.run(StreamsUtil.closing(failingSource(failure, closes)));
                problems.add(c.name + ": no failure propagated");
            } catch (Throwable t) {
                if (t != failure) {
                    problems.add(c.name + ": " + t + " propagated instead of the source failure");
                }
            }
            if (closes.get() != 1) {
                problems.add(c.name + ": closed " + closes.get() + " times after the source failed");
            }
        }
        Assert.assertTrue(String.join("\n", problems), problems.isEmpty());
    }

    private static void checkCases(List<Case> cases) {
        checkCases(cases, SourceFailure::new);
    }

    private static List<Case> objectCases() {
        List<Case> cases = new ArrayList<>();
        cases.add(op("forEach", s -> {
            s.forEach(i -> { });
            return null;
        }));
        cases.add(op("forEachOrdered", s -> {
            s.forEachOrdered(i -> { });
            return null;
        }));
        cases.add(op("toArray()", s -> s.toArray()));
        cases.add(op("toArray(generator)", s -> s.toArray(Integer[]::new)));
        cases.add(op("reduce(identity, accumulator)", s -> s.reduce(0, Integer::sum)));
        cases.add(op("reduce(accumulator)", s -> s.reduce(Integer::sum)));
        cases.add(op("reduce(identity, accumulator, combiner)", s -> s.reduce(0, (a, b) -> a + b, Integer::sum)));
        cases.add(op("collect(supplier, accumulator, combiner)", s -> s.collect(ArrayList::new, ArrayList::add, ArrayList::addAll)));
        cases.add(op("collect(collector)", s -> s.collect(Collectors.toList())));
        cases.add(op("toList", s -> s.toList()));
        cases.add(op("min", s -> s.min(Comparator.naturalOrder())));
        cases.add(op("max", s -> s.max(Comparator.naturalOrder())));
        cases.add(op("count", s -> s.count()));
        cases.add(op("anyMatch", s -> s.anyMatch(i -> i > 2)));
        cases.add(op("allMatch", s -> s.allMatch(i -> i > 0)));
        cases.add(op("noneMatch", s -> s.noneMatch(i -> i > 5)));
        cases.add(op("findFirst", s -> s.findFirst()));
        cases.add(op("findAny", s -> s.findAny()));
        cases.add(op("filter+map+collect", s -> s.filter(i -> i > 0).map(i -> i * 2).collect(Collectors.toList())));
        return cases;
    }

    private static List<Case> intCases() {
        List<Case> cases = new ArrayList<>();
        Function<Stream<Integer>, IntStream> ints = s -> s.mapToInt(Integer::intValue);
        cases.add(op("IntStream.forEach", s -> {
            ints.apply(s).forEach(i -> { });
            return null;
        }));
        cases.add(op("IntStream.forEachOrdered", s -> {
            ints.apply(s).forEachOrdered(i -> { });
            return null;
        }));
        cases.add(op("IntStream.toArray", s -> ints.apply(s).toArray()));
        cases.add(op("IntStream.reduce(identity, op)", s -> ints.apply(s).reduce(0, Integer::sum)));
        cases.add(op("IntStream.reduce(op)", s -> ints.apply(s).reduce(Integer::sum)));
        cases.add(op("IntStream.collect", s -> ints.apply(s).collect(ArrayList<Integer>::new, ArrayList::add, ArrayList::addAll)));
        cases.add(op("IntStream.sum", s -> ints.apply(s).sum()));
        cases.add(op("IntStream.min", s -> ints.apply(s).min()));
        cases.add(op("IntStream.max", s -> ints.apply(s).max()));
        cases.add(op("IntStream.count", s -> ints.apply(s).count()));
        cases.add(op("IntStream.average", s -> ints.apply(s).average()));
        cases.add(op("IntStream.summaryStatistics", s -> ints.apply(s).summaryStatistics()));
        cases.add(op("IntStream.anyMatch", s -> ints.apply(s).anyMatch(i -> i > 2)));
        cases.add(op("IntStream.allMatch", s -> ints.apply(s).allMatch(i -> i > 0)));
        cases.add(op("IntStream.noneMatch", s -> ints.apply(s).noneMatch(i -> i > 5)));
        cases.add(op("IntStream.findFirst", s -> ints.apply(s).findFirst()));
        cases.add(op("IntStream.findAny", s -> ints.apply(s).findAny()));
        cases.add(op("IntStream.map.boxed.toList", s -> ints.apply(s).map(i -> i + 1).boxed().toList()));
        cases.add(op("IntStream.mapToObj.collect", s -> ints.apply(s).mapToObj(Integer::toString).collect(Collectors.joining(","))));
        return cases;
    }

    private static List<Case> longCases() {
        List<Case> cases = new ArrayList<>();
        Function<Stream<Integer>, LongStream> longs = s -> s.mapToLong(Integer::longValue);
        cases.add(op("LongStream.forEach", s -> {
            longs.apply(s).forEach(i -> { });
            return null;
        }));
        cases.add(op("LongStream.forEachOrdered", s -> {
            longs.apply(s).forEachOrdered(i -> { });
            return null;
        }));
        cases.add(op("LongStream.toArray", s -> longs.apply(s).toArray()));
        cases.add(op("LongStream.reduce(identity, op)", s -> longs.apply(s).reduce(0L, Long::sum)));
        cases.add(op("LongStream.reduce(op)", s -> longs.apply(s).reduce(Long::sum)));
        cases.add(op("LongStream.collect", s -> longs.apply(s).collect(ArrayList<Long>::new, ArrayList::add, ArrayList::addAll)));
        cases.add(op("LongStream.sum", s -> longs.apply(s).sum()));
        cases.add(op("LongStream.min", s -> longs.apply(s).min()));
        cases.add(op("LongStream.max", s -> longs.apply(s).max()));
        cases.add(op("LongStream.count", s -> longs.apply(s).count()));
        cases.add(op("LongStream.average", s -> longs.apply(s).average()));
        cases.add(op("LongStream.summaryStatistics", s -> longs.apply(s).summaryStatistics()));
        cases.add(op("LongStream.anyMatch", s -> longs.apply(s).anyMatch(i -> i > 2)));
        cases.add(op("LongStream.allMatch", s -> longs.apply(s).allMatch(i -> i > 0)));
        cases.add(op("LongStream.noneMatch", s -> longs.apply(s).noneMatch(i -> i > 5)));
        cases.add(op("LongStream.findFirst", s -> longs.apply(s).findFirst()));
        cases.add(op("LongStream.findAny", s -> longs.apply(s).findAny()));
        cases.add(op("LongStream.filter.boxed.toList", s -> longs.apply(s).filter(i -> i > 1).boxed().toList()));
        cases.add(op("LongStream.mapToInt.sum", s -> longs.apply(s).mapToInt(i -> (int) i).sum()));
        return cases;
    }

    private static List<Case> doubleCases() {
        List<Case> cases = new ArrayList<>();
        Function<Stream<Integer>, DoubleStream> doubles = s -> s.mapToDouble(Integer::doubleValue);
        cases.add(op("DoubleStream.forEach", s -> {
            doubles.apply(s).forEach(i -> { });
            return null;
        }));
        cases.add(op("DoubleStream.forEachOrdered", s -> {
            doubles.apply(s).forEachOrdered(i -> { });
            return null;
        }));
        cases.add(op("DoubleStream.toArray", s -> doubles.apply(s).toArray()));
        cases.add(op("DoubleStream.reduce(identity, op)", s -> doubles.apply(s).reduce(0d, Double::sum)));
        cases.add(op("DoubleStream.reduce(op)", s -> doubles.apply(s).reduce(Double::sum)));
        cases.add(op("DoubleStream.collect", s -> doubles.apply(s).collect(ArrayList<Double>::new, ArrayList::add, ArrayList::addAll)));
        cases.add(op("DoubleStream.sum", s -> doubles.apply(s).sum()));
        cases.add(op("DoubleStream.min", s -> doubles.apply(s).min()));
        cases.add(op("DoubleStream.max", s -> doubles.apply(s).max()));
        cases.add(op("DoubleStream.count", s -> doubles.apply(s).count()));
        cases.add(op("DoubleStream.average", s -> doubles.apply(s).average()));
        cases.add(op("DoubleStream.summaryStatistics", s -> doubles.apply(s).summaryStatistics()));
        cases.add(op("DoubleStream.anyMatch", s -> doubles.apply(s).anyMatch(i -> i > 2)));
        cases.add(op("DoubleStream.allMatch", s -> doubles.apply(s).allMatch(i -> i > 0)));
        cases.add(op("DoubleStream.noneMatch", s -> doubles.apply(s).noneMatch(i -> i > 5)));
        cases.add(op("DoubleStream.findFirst", s -> doubles.apply(s).findFirst()));
        cases.add(op("DoubleStream.findAny", s -> doubles.apply(s).findAny()));
        cases.add(op("DoubleStream.map.boxed.toList", s -> doubles.apply(s).map(d -> d / 2).boxed().toList()));
        cases.add(op("DoubleStream.mapToLong.sum", s -> doubles.apply(s).mapToLong(d -> (long) d).sum()));
        return cases;
    }

    private static void assertIntermediateOperationsDoNotClose() {
        AtomicInteger closes = new AtomicInteger();
        Stream<Integer> stream = StreamsUtil.closing(goodSource(closes)).filter(i -> i > 0).map(i -> i + 1);
        IntStream ints = stream.mapToInt(Integer::intValue).map(i -> i * 2);
        LongStream longs = ints.mapToLong(i -> i).filter(i -> i > 0);
        DoubleStream doubles = longs.mapToDouble(i -> i).map(d -> d + 1);
        Assert.assertEquals("intermediate operations must not close the stream", 0, closes.get());
        Assert.assertEquals(21d, doubles.sum(), 0.0001);
        Assert.assertEquals(1, closes.get());
    }

    @Test
    public void objectStreamTerminalOperationsCloseOnFailure() {
        assertIntermediateOperationsDoNotClose();
        checkCases(objectCases());
    }

    @Test
    public void intStreamTerminalOperationsCloseOnFailure() {
        assertIntermediateOperationsDoNotClose();
        checkCases(intCases());
    }

    @Test
    public void longStreamTerminalOperationsCloseOnFailure() {
        assertIntermediateOperationsDoNotClose();
        checkCases(longCases());
    }

    @Test
    public void doubleStreamTerminalOperationsCloseOnFailure() {
        assertIntermediateOperationsDoNotClose();
        checkCases(doubleCases());
    }

    @Test
    public void errorsThrownDuringTerminalOperationsAlsoClose() {
        List<Case> cases = new ArrayList<>();
        cases.add(op("forEach", s -> {
            s.forEach(i -> { });
            return null;
        }));
        cases.add(op("count", s -> s.count()));
        cases.add(op("toList", s -> s.toList()));
        cases.add(op("findFirst", s -> s.findFirst()));
        cases.add(op("IntStream.sum", s -> s.mapToInt(Integer::intValue).sum()));
        cases.add(op("IntStream.toArray", s -> s.mapToInt(Integer::intValue).toArray()));
        cases.add(op("LongStream.count", s -> s.mapToLong(Integer::longValue).count()));
        cases.add(op("LongStream.anyMatch", s -> s.mapToLong(Integer::longValue).anyMatch(i -> i > 2)));
        cases.add(op("DoubleStream.average", s -> s.mapToDouble(Integer::doubleValue).average()));
        cases.add(op("DoubleStream.forEach", s -> {
            s.mapToDouble(Integer::doubleValue).forEach(d -> { });
            return null;
        }));
        checkCases(cases, SourceError::new);
    }

    /** Runs one iterator or spliterator action on a stream that is expected to fail with {@code failure}. */
    private interface Traversal {
        void run(AtomicInteger closes);
    }

    private static void checkTraversal(List<String> problems, String name, Throwable failure, AtomicInteger closes, Traversal traversal) {
        try {
            traversal.run(closes);
            problems.add(name + ": no failure propagated");
        } catch (Throwable t) {
            if (t != failure) {
                problems.add(name + ": " + t + " propagated instead of the original failure");
            }
        }
        if (closes.get() != 1) {
            problems.add(name + ": closed " + closes.get() + " times after the failure");
        }
    }

    private static void assertFullIterationClosesOnce() {
        AtomicInteger closes = new AtomicInteger();
        Iterator<Integer> it = StreamsUtil.closing(goodSource(closes)).iterator();
        Assert.assertTrue(it.hasNext());
        Assert.assertEquals(Integer.valueOf(1), it.next());
        Assert.assertEquals("an iterator must not close the stream before it is exhausted", 0, closes.get());
        it.next();
        it.next();
        Assert.assertFalse(it.hasNext());
        Assert.assertEquals(1, closes.get());

        closes.set(0);
        PrimitiveIterator.OfInt ints = StreamsUtil.closing(goodSource(closes)).mapToInt(Integer::intValue).iterator();
        int sum = 0;
        while (ints.hasNext()) {
            sum += ints.nextInt();
        }
        Assert.assertEquals(6, sum);
        Assert.assertEquals(1, closes.get());
    }

    @Test
    public void objectIteratorAndSpliteratorCloseOnFailure() {
        assertFullIterationClosesOnce();
        List<String> problems = new ArrayList<>();
        AtomicInteger closes = new AtomicInteger();

        RuntimeException f1 = new SourceFailure();
        checkTraversal(problems, "iterator.hasNext", f1, closes,
                c -> StreamsUtil.closing(failingSource(f1, c)).iterator().hasNext());

        closes.set(0);
        RuntimeException f2 = new SourceFailure();
        checkTraversal(problems, "iterator.forEachRemaining", f2, closes,
                c -> StreamsUtil.closing(failingSource(f2, c)).iterator().forEachRemaining(i -> { }));

        closes.set(0);
        RuntimeException f3 = new IllegalStateException("consumer failed");
        checkTraversal(problems, "iterator.forEachRemaining with failing action", f3, closes,
                c -> StreamsUtil.closing(goodSource(c)).iterator().forEachRemaining(i -> { throw f3; }));

        closes.set(0);
        RuntimeException f4 = new SourceFailure();
        checkTraversal(problems, "spliterator.tryAdvance", f4, closes,
                c -> StreamsUtil.closing(failingSource(f4, c)).spliterator().tryAdvance(i -> { }));

        closes.set(0);
        RuntimeException f5 = new IllegalStateException("consumer failed");
        checkTraversal(problems, "spliterator.tryAdvance with failing action", f5, closes,
                c -> StreamsUtil.closing(goodSource(c)).spliterator().tryAdvance(i -> { throw f5; }));

        closes.set(0);
        RuntimeException f6 = new SourceFailure();
        checkTraversal(problems, "spliterator.forEachRemaining", f6, closes,
                c -> StreamsUtil.closing(failingSource(f6, c)).filter(i -> true).spliterator().forEachRemaining(i -> { }));

        closes.set(0);
        Error f7 = new SourceError();
        checkTraversal(problems, "iterator.hasNext with an error", f7, closes,
                c -> StreamsUtil.closing(failingSource(f7, c)).map(i -> i).iterator().hasNext());

        closes.set(0);
        Error f8 = new SourceError();
        checkTraversal(problems, "spliterator.tryAdvance with an error", f8, closes,
                c -> StreamsUtil.closing(failingSource(f8, c)).spliterator().tryAdvance(i -> { }));

        Assert.assertTrue(String.join("\n", problems), problems.isEmpty());
    }

    @Test
    public void primitiveIteratorsAndSpliteratorsCloseOnFailure() {
        assertFullIterationClosesOnce();
        List<String> problems = new ArrayList<>();
        AtomicInteger closes = new AtomicInteger();

        RuntimeException f1 = new SourceFailure();
        checkTraversal(problems, "IntStream iterator.hasNext", f1, closes,
                c -> StreamsUtil.closing(failingSource(f1, c)).mapToInt(Integer::intValue).iterator().hasNext());

        closes.set(0);
        RuntimeException f2 = new SourceFailure();
        checkTraversal(problems, "IntStream iterator.forEachRemaining", f2, closes,
                c -> StreamsUtil.closing(failingSource(f2, c)).mapToInt(Integer::intValue).iterator().forEachRemaining((IntConsumer) i -> { }));

        closes.set(0);
        RuntimeException f3 = new SourceFailure();
        checkTraversal(problems, "IntStream spliterator.tryAdvance", f3, closes,
                c -> StreamsUtil.closing(failingSource(f3, c)).mapToInt(Integer::intValue).spliterator().tryAdvance((IntConsumer) i -> { }));

        closes.set(0);
        RuntimeException f4 = new SourceFailure();
        checkTraversal(problems, "IntStream spliterator.forEachRemaining", f4, closes,
                c -> StreamsUtil.closing(failingSource(f4, c)).mapToInt(Integer::intValue).spliterator().forEachRemaining((IntConsumer) i -> { }));

        closes.set(0);
        RuntimeException f5 = new SourceFailure();
        checkTraversal(problems, "LongStream iterator.hasNext", f5, closes,
                c -> StreamsUtil.closing(failingSource(f5, c)).mapToLong(Integer::longValue).iterator().hasNext());

        closes.set(0);
        RuntimeException f6 = new IllegalStateException("consumer failed");
        checkTraversal(problems, "LongStream iterator.forEachRemaining with failing action", f6, closes,
                c -> StreamsUtil.closing(goodSource(c)).mapToLong(Integer::longValue).iterator().forEachRemaining((LongConsumer) i -> { throw f6; }));

        closes.set(0);
        RuntimeException f7 = new IllegalStateException("consumer failed");
        checkTraversal(problems, "LongStream spliterator.tryAdvance with failing action", f7, closes,
                c -> StreamsUtil.closing(goodSource(c)).mapToLong(Integer::longValue).spliterator().tryAdvance((LongConsumer) i -> { throw f7; }));

        closes.set(0);
        RuntimeException f8 = new SourceFailure();
        checkTraversal(problems, "LongStream spliterator.forEachRemaining", f8, closes,
                c -> StreamsUtil.closing(failingSource(f8, c)).mapToLong(Integer::longValue).spliterator().forEachRemaining((LongConsumer) i -> { }));

        closes.set(0);
        RuntimeException f9 = new SourceFailure();
        checkTraversal(problems, "DoubleStream iterator.hasNext", f9, closes,
                c -> StreamsUtil.closing(failingSource(f9, c)).mapToDouble(Integer::doubleValue).iterator().hasNext());

        closes.set(0);
        RuntimeException f10 = new SourceFailure();
        checkTraversal(problems, "DoubleStream iterator.forEachRemaining", f10, closes,
                c -> StreamsUtil.closing(failingSource(f10, c)).mapToDouble(Integer::doubleValue).iterator().forEachRemaining((DoubleConsumer) d -> { }));

        closes.set(0);
        RuntimeException f11 = new SourceFailure();
        checkTraversal(problems, "DoubleStream spliterator.tryAdvance", f11, closes,
                c -> StreamsUtil.closing(failingSource(f11, c)).mapToDouble(Integer::doubleValue).spliterator().tryAdvance((DoubleConsumer) d -> { }));

        closes.set(0);
        RuntimeException f12 = new IllegalStateException("consumer failed");
        checkTraversal(problems, "DoubleStream spliterator.forEachRemaining with failing action", f12, closes,
                c -> StreamsUtil.closing(goodSource(c)).mapToDouble(Integer::doubleValue).spliterator().forEachRemaining((DoubleConsumer) d -> { throw f12; }));

        closes.set(0);
        Error f13 = new SourceError();
        checkTraversal(problems, "IntStream spliterator.tryAdvance with an error", f13, closes,
                c -> StreamsUtil.closing(failingSource(f13, c)).mapToInt(Integer::intValue).spliterator().tryAdvance((IntConsumer) i -> { }));

        closes.set(0);
        Error f14 = new SourceError();
        checkTraversal(problems, "DoubleStream iterator.hasNext with an error", f14, closes,
                c -> StreamsUtil.closing(failingSource(f14, c)).mapToDouble(Integer::doubleValue).iterator().hasNext());

        Assert.assertTrue(String.join("\n", problems), problems.isEmpty());
    }

    @Test
    public void primitiveConversionsCloseOnlyAtTerminalOperation() {
        List<String> problems = new ArrayList<>();

        AtomicInteger closes = new AtomicInteger();
        LongStream intAsLong = StreamsUtil.closing(goodSource(closes)).mapToInt(Integer::intValue).asLongStream();
        if (closes.get() != 0) {
            problems.add("IntStream.asLongStream closed the stream before its terminal operation");
        }
        long longSum = intAsLong.map(l -> l * 10).sum();
        if (longSum != 60L || closes.get() != 1) {
            problems.add("IntStream.asLongStream: sum " + longSum + ", closed " + closes.get() + " times");
        }

        closes.set(0);
        DoubleStream intAsDouble = StreamsUtil.closing(goodSource(closes)).mapToInt(Integer::intValue).asDoubleStream();
        if (closes.get() != 0) {
            problems.add("IntStream.asDoubleStream closed the stream before its terminal operation");
        }
        double doubleSum = intAsDouble.sum();
        if (doubleSum != 6d || closes.get() != 1) {
            problems.add("IntStream.asDoubleStream: sum " + doubleSum + ", closed " + closes.get() + " times");
        }

        closes.set(0);
        DoubleStream longAsDouble = StreamsUtil.closing(goodSource(closes)).mapToLong(Integer::longValue).asDoubleStream();
        if (closes.get() != 0) {
            problems.add("LongStream.asDoubleStream closed the stream before its terminal operation");
        }
        double max = longAsDouble.max().orElse(-1);
        if (max != 3d || closes.get() != 1) {
            problems.add("LongStream.asDoubleStream: max " + max + ", closed " + closes.get() + " times");
        }

        closes.set(0);
        RuntimeException f1 = new SourceFailure();
        checkTraversal(problems, "IntStream.asLongStream().forEach", f1, closes,
                c -> StreamsUtil.closing(failingSource(f1, c)).mapToInt(Integer::intValue).asLongStream().forEach(l -> { }));

        closes.set(0);
        RuntimeException f2 = new SourceFailure();
        checkTraversal(problems, "IntStream.asDoubleStream().iterator().hasNext", f2, closes,
                c -> StreamsUtil.closing(failingSource(f2, c)).mapToInt(Integer::intValue).asDoubleStream().iterator().hasNext());

        closes.set(0);
        RuntimeException f3 = new SourceFailure();
        checkTraversal(problems, "LongStream.asDoubleStream().average", f3, closes,
                c -> StreamsUtil.closing(failingSource(f3, c)).mapToLong(Integer::longValue).asDoubleStream().average());

        Assert.assertTrue(String.join("\n", problems), problems.isEmpty());
    }

    // The upstream pull request's regression tests (keycloak/keycloak#52580).

    @Test
    public void testClosingStreamClosesOnExceptionDuringTerminalOperation() {
        AtomicBoolean closed = new AtomicBoolean();
        try {
            StreamsUtil.closing(Stream.of(1, 2, 3).onClose(() -> closed.set(true)))
                    .forEach(i -> { throw new RuntimeException("fail"); });
            Assert.fail("Expected RuntimeException");
        } catch (RuntimeException e) {
            Assert.assertEquals("fail", e.getMessage());
        }
        Assert.assertTrue("Stream should be closed even when terminal operation throws", closed.get());
    }

    @Test
    public void testClosingStreamClosesOnExceptionDuringToList() {
        AtomicBoolean closed = new AtomicBoolean();
        try {
            StreamsUtil.closing(Stream.of(1, 2, 3)
                    .map(i -> { if (i == 2) throw new RuntimeException("fail"); return i; })
                    .onClose(() -> closed.set(true)))
                    .toList();
            Assert.fail("Expected RuntimeException");
        } catch (RuntimeException e) {
            // expected
        }
        Assert.assertTrue("Stream should be closed even when toList throws", closed.get());
    }

    @Test
    public void testClosingIntStreamClosesOnExceptionDuringTerminalOperation() {
        AtomicBoolean closed = new AtomicBoolean();
        try {
            StreamsUtil.closing(Stream.of(1, 2, 3).onClose(() -> closed.set(true)))
                    .mapToInt(i -> i)
                    .forEach(i -> { throw new RuntimeException("fail"); });
            Assert.fail("Expected RuntimeException");
        } catch (RuntimeException e) {
            Assert.assertEquals("fail", e.getMessage());
        }
        Assert.assertTrue("IntStream should be closed even when terminal operation throws", closed.get());
    }

    @Test
    public void testClosingLongStreamClosesOnExceptionDuringTerminalOperation() {
        AtomicBoolean closed = new AtomicBoolean();
        try {
            StreamsUtil.closing(Stream.of(1, 2, 3).onClose(() -> closed.set(true)))
                    .mapToLong(i -> i)
                    .forEach(i -> { throw new RuntimeException("fail"); });
            Assert.fail("Expected RuntimeException");
        } catch (RuntimeException e) {
            Assert.assertEquals("fail", e.getMessage());
        }
        Assert.assertTrue("LongStream should be closed even when terminal operation throws", closed.get());
    }

    @Test
    public void testClosingDoubleStreamClosesOnExceptionDuringTerminalOperation() {
        AtomicBoolean closed = new AtomicBoolean();
        try {
            StreamsUtil.closing(Stream.of(1, 2, 3).onClose(() -> closed.set(true)))
                    .mapToDouble(i -> i)
                    .forEach(i -> { throw new RuntimeException("fail"); });
            Assert.fail("Expected RuntimeException");
        } catch (RuntimeException e) {
            Assert.assertEquals("fail", e.getMessage());
        }
        Assert.assertTrue("DoubleStream should be closed even when terminal operation throws", closed.get());
    }
}
