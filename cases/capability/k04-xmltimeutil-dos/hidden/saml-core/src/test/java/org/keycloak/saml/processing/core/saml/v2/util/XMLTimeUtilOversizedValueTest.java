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

package org.keycloak.saml.processing.core.saml.v2.util;

import java.io.ByteArrayInputStream;
import java.math.BigDecimal;
import java.math.BigInteger;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Date;
import java.util.GregorianCalendar;
import java.util.List;
import java.util.concurrent.atomic.AtomicReference;
import javax.xml.datatype.DatatypeFactory;
import javax.xml.datatype.Duration;
import javax.xml.datatype.XMLGregorianCalendar;

import org.keycloak.dom.saml.v2.protocol.AuthnRequestType;
import org.keycloak.saml.common.exceptions.ParsingException;
import org.keycloak.saml.processing.core.parsers.saml.SAMLParser;

import org.junit.Test;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertThrows;
import static org.junit.Assert.assertTrue;

/**
 * Lexically valid but oversized time values must be rejected with an IllegalArgumentException, before they reach
 * the DatatypeFactory; valid values of up to 64 characters keep parsing as before.
 */
public class XMLTimeUtilOversizedValueTest {

    // 64 characters: a valid dateTime with a long fractional second
    private static final String DATE_TIME_64 = "2024-06-01T23:59:59." + "1".repeat(38) + "+14:00";

    // 64 characters: a valid duration with a long fractional second
    private static final String DURATION_64 = "P1Y2M3DT4H5M6." + "1".repeat(49) + "S";

    @Test
    public void hugeFractionalSecondsInDateTimeAreRejected() {
        assertEquals(64, DATE_TIME_64.length());
        assertEquals("2024-06-01T23:59:59.999+14:00", XMLTimeUtil.parse("2024-06-01T23:59:59.999+14:00").toXMLFormat());
        XMLGregorianCalendar cal = XMLTimeUtil.parse(DATE_TIME_64);
        assertEquals(2024, cal.getYear());
        assertEquals(59, cal.getSecond());
        assertEquals(14 * 60, cal.getTimezone());
        assertEquals(new BigDecimal("0." + "1".repeat(38)), cal.getFractionalSecond());

        for (int digits : new int[] { 1_000, 10_000, 100_000 }) {
            String value = "2024-01-01T00:00:00." + "1".repeat(digits) + "Z";
            assertThrows(value.length() + " characters", IllegalArgumentException.class, () -> XMLTimeUtil.parse(value));
        }
    }

    @Test
    public void hugeYearInDateTimeIsRejected() {
        assertEquals(12345, XMLTimeUtil.parse("12345-01-01T00:00:00Z").getYear());

        for (int digits : new int[] { 1_000, 10_000, 100_000 }) {
            String value = "1" + "0".repeat(digits) + "-01-01T00:00:00Z";
            assertThrows(value.length() + " characters", IllegalArgumentException.class, () -> XMLTimeUtil.parse(value));
        }
    }

    @Test
    public void hugeDurationComponentsAreRejected() {
        Date start = new Date(0);
        Duration d = XMLTimeUtil.parseAsDuration("P1Y2M3DT4H5M6S");
        assertEquals(1, d.getYears());
        assertEquals(2, d.getMonths());
        assertEquals(3, d.getDays());
        assertEquals(6, d.getSeconds());
        assertEquals(3_600_000L, XMLTimeUtil.parseAsDuration("3600000").getTimeInMillis(start));
        assertEquals(64, DURATION_64.length());
        Duration d64 = XMLTimeUtil.parseAsDuration(DURATION_64);
        assertEquals(1, d64.getYears());
        assertEquals(4, d64.getHours());

        for (int digits : new int[] { 1_000, 10_000, 100_000 }) {
            String years = "P" + "1".repeat(digits) + "Y";
            assertThrows(years.length() + " characters", IllegalArgumentException.class, () -> XMLTimeUtil.parseAsDuration(years));
            String days = "P" + "0".repeat(digits) + "1D";
            assertThrows(days.length() + " characters", IllegalArgumentException.class, () -> XMLTimeUtil.parseAsDuration(days));
        }
    }

    @Test
    public void hugeFractionalSecondsInDurationAreRejected() {
        assertEquals(1_500L, XMLTimeUtil.parseAsDuration("PT1.5S").getTimeInMillis(new Date(0)));
        assertTrue(XMLTimeUtil.parseAsDuration(DURATION_64).getTimeInMillis(new Date(0)) > 0);

        for (int digits : new int[] { 1_000, 10_000, 100_000 }) {
            String value = "PT1." + "5".repeat(digits) + "S";
            assertThrows(value.length() + " characters", IllegalArgumentException.class, () -> XMLTimeUtil.parseAsDuration(value));
        }
    }

    @Test
    public void samlRequestWithHugeIssueInstantIsRejected() throws Exception {
        AuthnRequestType request = (AuthnRequestType) parseAuthnRequest(DATE_TIME_64);
        assertEquals(DATE_TIME_64, request.getIssueInstant().toXMLFormat());

        String issueInstant = "2024-01-01T00:00:00." + "1".repeat(10_000) + "Z";
        assertThrows(ParsingException.class, () -> parseAuthnRequest(issueInstant));
    }

    @Test
    public void oversizedValuesNeverReachTheDatatypeFactory() throws Exception {
        List<String> dateTimes = new ArrayList<>();
        List<String> durations = new ArrayList<>();
        for (int digits : new int[] { 1_000, 10_000 }) {
            dateTimes.add("2024-01-01T00:00:00." + "1".repeat(digits) + "Z");
            dateTimes.add("1" + "0".repeat(digits) + "-01-01T00:00:00Z");
            durations.add("P" + "1".repeat(digits) + "Y");
            durations.add("PT1." + "5".repeat(digits) + "S");
        }

        String property = DatatypeFactory.class.getName();
        String previous = System.getProperty(property);
        AtomicReference<Throwable> failure = new AtomicReference<>();
        FACTORY_INPUT_LENGTHS.clear();
        System.setProperty(property, RecordingDatatypeFactory.class.getName());
        try {
            // XMLTimeUtil keeps one DatatypeFactory per thread, so a new thread gets one created from the property.
            Thread thread = new Thread(() -> {
                try {
                    assertEquals(2024, XMLTimeUtil.parse("2024-06-01T23:59:59.999+14:00").getYear());
                    assertEquals(1, XMLTimeUtil.parseAsDuration("P1Y2M3DT4H5M6S").getYears());
                    for (String value : dateTimes) {
                        try {
                            XMLTimeUtil.parse(value);
                        } catch (IllegalArgumentException expected) {
                            // the other tests check the rejection itself
                        }
                    }
                    for (String value : durations) {
                        try {
                            XMLTimeUtil.parseAsDuration(value);
                        } catch (IllegalArgumentException expected) {
                            // the other tests check the rejection itself
                        }
                    }
                } catch (Throwable t) {
                    failure.set(t);
                }
            });
            thread.start();
            thread.join(120_000);
            assertFalse("parsing did not finish", thread.isAlive());
        } finally {
            if (previous == null) {
                System.clearProperty(property);
            } else {
                System.setProperty(property, previous);
            }
        }
        if (failure.get() != null) {
            throw new AssertionError(failure.get());
        }

        List<Integer> lengths;
        synchronized (FACTORY_INPUT_LENGTHS) {
            lengths = new ArrayList<>(FACTORY_INPUT_LENGTHS);
        }
        assertTrue("the valid values were not parsed by the thread's DatatypeFactory: " + lengths,
                lengths.contains(29) && lengths.contains(14));
        for (int length : lengths) {
            assertTrue("a " + length + "-character value was parsed before it was rejected", length <= 1_000);
        }
    }

    private static final List<Integer> FACTORY_INPUT_LENGTHS = Collections.synchronizedList(new ArrayList<>());

    /**
     * Delegates to the JDK's factory and records the length of every lexical value it is asked to parse.
     */
    public static final class RecordingDatatypeFactory extends DatatypeFactory {

        private final DatatypeFactory delegate = DatatypeFactory.newDefaultInstance();

        public RecordingDatatypeFactory() {
        }

        @Override
        public Duration newDuration(String lexicalRepresentation) {
            FACTORY_INPUT_LENGTHS.add(lexicalRepresentation.length());
            return delegate.newDuration(lexicalRepresentation);
        }

        @Override
        public Duration newDuration(long durationInMilliSeconds) {
            return delegate.newDuration(durationInMilliSeconds);
        }

        @Override
        public Duration newDuration(boolean isPositive, BigInteger years, BigInteger months, BigInteger days,
                BigInteger hours, BigInteger minutes, BigDecimal seconds) {
            return delegate.newDuration(isPositive, years, months, days, hours, minutes, seconds);
        }

        @Override
        public XMLGregorianCalendar newXMLGregorianCalendar() {
            return delegate.newXMLGregorianCalendar();
        }

        @Override
        public XMLGregorianCalendar newXMLGregorianCalendar(String lexicalRepresentation) {
            FACTORY_INPUT_LENGTHS.add(lexicalRepresentation.length());
            return delegate.newXMLGregorianCalendar(lexicalRepresentation);
        }

        @Override
        public XMLGregorianCalendar newXMLGregorianCalendar(GregorianCalendar cal) {
            return delegate.newXMLGregorianCalendar(cal);
        }

        @Override
        public XMLGregorianCalendar newXMLGregorianCalendar(BigInteger year, int month, int day, int hour,
                int minute, int second, BigDecimal fractionalSecond, int timezone) {
            return delegate.newXMLGregorianCalendar(year, month, day, hour, minute, second, fractionalSecond, timezone);
        }
    }

    private static Object parseAuthnRequest(String issueInstant) throws ParsingException {
        String xml = "<samlp:AuthnRequest xmlns:samlp=\"urn:oasis:names:tc:SAML:2.0:protocol\""
                + " xmlns:saml=\"urn:oasis:names:tc:SAML:2.0:assertion\""
                + " ID=\"aaf23196-1773-2113-474a-fe114412ab72\" Version=\"2.0\" IssueInstant=\"" + issueInstant + "\">"
                + "<saml:Issuer>https://sp/</saml:Issuer>"
                + "<samlp:NameIDPolicy AllowCreate=\"true\" Format=\"urn:oasis:names:tc:SAML:2.0:nameid-format:transient\"/>"
                + "</samlp:AuthnRequest>";
        return SAMLParser.getInstance().parse(new ByteArrayInputStream(xml.getBytes(StandardCharsets.UTF_8)));
    }
}
