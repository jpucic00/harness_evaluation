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
 *
 */

package org.keycloak.common.util;

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Random;

import org.junit.jupiter.api.Assertions;
import org.junit.jupiter.api.Test;

public class StringPropertyReplacerDollarTest {

    private static final Map<String, String> PROPS = new HashMap<>();

    static {
        PROPS.put("a", "A");
        PROPS.put("b", "B");
        PROPS.put("amount", "100");
        PROPS.put("c", "1$");
    }

    @Test
    public void testDollarSignNotStartingPlaceholder() {
        Map<String, String> props = new HashMap<>();
        props.put("a", "A");
        props.put("b", "B");

        // a trailing '$' must be kept as-is, without appending a garbage character
        Assertions.assertEquals("A$", StringPropertyReplacer.replaceProperties("${a}$", props::get));
        Assertions.assertEquals("Bonjour A, total 25 $", StringPropertyReplacer.replaceProperties("Bonjour ${a}, total 25 $", props::get));

        // a '$' directly before a placeholder keeps its current behaviour
        Assertions.assertEquals("$B", StringPropertyReplacer.replaceProperties("$${b}", props::get));
        Assertions.assertEquals("A$${b}", StringPropertyReplacer.replaceProperties("${a}$${b}", props::get));

        // a '$' directly before the closing brace must not prevent the placeholder from being closed
        Assertions.assertEquals("5$ B", StringPropertyReplacer.replaceProperties("${x:5$} ${b}", props::get));
    }

    @Test
    public void testTrailingDollarIsKept() throws IOException {
        Assertions.assertEquals("A$", replace("${a}$"));
        Assertions.assertEquals("Total: 100 $", replace("Total: ${amount} $"));
        Assertions.assertEquals("A€$", replace("${a}€$"));
        Assertions.assertEquals("A$$", replace("${a}$$"));
        Assertions.assertEquals("1$", replace("${c}"));
        Assertions.assertEquals("1$B", replace("${c}${b}"));

        // an unclosed placeholder that ends with a '$' is kept as it is
        Assertions.assertEquals("${a$", replace("${a$"));
        Assertions.assertEquals("A ${b$", replace("${a} ${b$"));

        // the stream variant processes the whole input, also without any placeholder
        Assertions.assertEquals("$", replaceStream("$"));
        Assertions.assertEquals("price 5 $", replaceStream("price 5 $"));
        Assertions.assertEquals("A$", replaceStream("${a}$"));
        Assertions.assertEquals("${a$", replaceStream("${a$"));
    }

    @Test
    public void testDollarBeforeClosingBraceClosesPlaceholder() throws IOException {
        Assertions.assertEquals("5$", replace("${price:5$}"));
        Assertions.assertEquals("5$ B", replace("${x:5$} ${b}"));
        Assertions.assertEquals("Price: $5", replace("Price: ${undefined:$}5"));
        Assertions.assertEquals("1$", replace("${x:${y:1$}}"));
        Assertions.assertEquals("{$}", replace("${x:{$}}"));
        Assertions.assertEquals("{$} B", replace("${x:{$}} ${b}"));
        Assertions.assertEquals("5$", replaceStream("${price:5$}"));
        Assertions.assertEquals("A 5$", replaceStream("${a} ${price:5$}"));

        // a '$' followed by any other character is unchanged
        Assertions.assertEquals("A$xB", replace("${a}$x${b}"));
        Assertions.assertEquals("$x", replace("${x:$x}"));
        Assertions.assertEquals("A", replace("${a:$x}"));
        Assertions.assertEquals("A costs $5", replace("${a} costs $5"));
        Assertions.assertEquals("A}", replace("${a}}"));

        // a '$' directly before a placeholder keeps its current behaviour
        Assertions.assertEquals("$B", replace("$${b}"));
        Assertions.assertEquals("x$B", replace("x$${b}"));
        Assertions.assertEquals("A$${b}", replace("${a}$${b}"));
        Assertions.assertEquals("$${b}", replaceStream("$${b}"));
        Assertions.assertEquals("A$${b}", replaceStream("${a}$${b}"));
    }

    @Test
    public void testStreamWithoutPlaceholderIsUnchanged() throws IOException {
        List<String> inputs = new ArrayList<>(Arrays.asList(
                "", "$", "$$", "$}", "}$", "{$}", "a$", "a$$", "costs 5 $", "é$", "€ 5$", "$\n", "$ ", "{}$"));
        char[] alphabet = {'a', 'Z', '0', ' ', ':', ',', '{', '}', '$', '$', '$', 'é', '€', '\n'};
        Random random = new Random(20261119L);
        for (int i = 0; i < 2000; i++) {
            StringBuilder s = new StringBuilder();
            int length = random.nextInt(24);
            for (int j = 0; j < length; j++) {
                s.append(alphabet[random.nextInt(alphabet.length)]);
            }
            if (s.indexOf("${") == -1) {
                inputs.add(s.toString());
            }
        }
        for (String input : inputs) {
            Assertions.assertEquals(input, replaceStream(input), () -> "stream input '" + input + "'");
            Assertions.assertEquals(input, replace(input), () -> "string input '" + input + "'");
            Assertions.assertEquals("A" + input, replace("${a}" + input), () -> "input '${a}" + input + "'");
            Assertions.assertEquals("A" + input, replaceStream("${a}" + input), () -> "stream input '${a}" + input + "'");
        }
    }

    private static String replace(String input) {
        return StringPropertyReplacer.replaceProperties(input, PROPS::get);
    }

    private static String replaceStream(String input) throws IOException {
        try (InputStream is = StringPropertyReplacer.replaceProperties(
                new ByteArrayInputStream(input.getBytes(StandardCharsets.UTF_8)), PROPS::get)) {
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            byte[] buffer = new byte[256];
            int n;
            while ((n = is.read(buffer)) != -1) {
                out.write(buffer, 0, n);
            }
            return new String(out.toByteArray(), StandardCharsets.UTF_8);
        }
    }
}
