package org.keycloak.utils;

import org.junit.Test;

import static org.junit.Assert.assertEquals;

public class SanitizeQuotedBackslashTest {

    private static final String[] VALUES = {
            "\\",
            "\\\\",
            "\\\\\\",
            "a\\",
            "\\a",
            "\\\"",
            "\"\\",
            "\\'",
            "'\\",
            "a\\\", type=LOGIN",
            "a\\', type='LOGIN",
            "x\\\\\"y\\",
            "C:\\path\\to\\",
            "DOMAIN\\alice",
            "say \"hi\" and 'bye'",
            "plain value",
    };

    @Test
    public void backslashIsEscapedInsideDoubleQuotes() {
        assertEquals("back\\\\slash", StringUtil.sanitizeSpacesAndQuotes("back\\slash", '"'));
        assertEquals("trailing\\\\", StringUtil.sanitizeSpacesAndQuotes("trailing\\", '"'));
        assertEquals("\\\\\\\\", StringUtil.sanitizeSpacesAndQuotes("\\\\", '"'));
        assertEquals("a\\\\\\\", type=LOGIN", StringUtil.sanitizeSpacesAndQuotes("a\\\", type=LOGIN", '"'));
        assertEquals("tab\\\\ here", StringUtil.sanitizeSpacesAndQuotes("tab\\\there", '"'));
        assertEquals("plain value", StringUtil.sanitizeSpacesAndQuotes("plain value", '"'));

        // without a quote character nothing is escaped
        assertEquals("back\\slash", StringUtil.sanitizeSpacesAndQuotes("back\\slash", null));
        assertEquals("trailing\\", StringUtil.sanitizeSpacesAndQuotes("trailing\\", null));
        assertEquals("a\\\" b", StringUtil.sanitizeSpacesAndQuotes("a\\\"\tb", null));
    }

    @Test
    public void backslashIsEscapedInsideSingleQuotes() {
        assertEquals("a\\\\\\'", StringUtil.sanitizeSpacesAndQuotes("a\\'", '\''));
        assertEquals("trailing\\\\", StringUtil.sanitizeSpacesAndQuotes("trailing\\", '\''));
        assertEquals("it\\'s", StringUtil.sanitizeSpacesAndQuotes("it's", '\''));
        // the double quote is not the quote character here
        assertEquals("say \"hi\" \\\\", StringUtil.sanitizeSpacesAndQuotes("say \"hi\" \\", '\''));
    }

    @Test
    public void quotedValueReadsBackUnchanged() {
        for (char quote : new char[] {'"', '\''}) {
            for (String value : VALUES) {
                assertReadsBack(value, quote);
            }
        }
    }

    /**
     * Quotes the sanitized value and reads it back the way a backslash-aware log parser
     * does: a backslash takes the next character literally, an unescaped quote ends the value.
     */
    private static void assertReadsBack(String value, char quote) {
        String quoted = quote + StringUtil.sanitizeSpacesAndQuotes(value, quote) + quote;
        StringBuilder read = new StringBuilder();
        int i = 1;
        while (i < quoted.length()) {
            char c = quoted.charAt(i);
            if (c == '\\' && i + 1 < quoted.length()) {
                read.append(quoted.charAt(i + 1));
                i += 2;
            } else if (c == quote) {
                break;
            } else {
                read.append(c);
                i++;
            }
        }
        assertEquals("closing quote of " + quoted, quoted.length() - 1, i);
        assertEquals("value read back from " + quoted, value, read.toString());
    }
}
