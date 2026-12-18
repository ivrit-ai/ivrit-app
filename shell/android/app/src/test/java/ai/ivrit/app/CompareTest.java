package ai.ivrit.app;

import static org.junit.Assert.assertEquals;

import java.util.Arrays;
import java.util.Collections;
import org.json.JSONArray;
import org.json.JSONObject;
import org.junit.Test;

public class CompareTest {
    @Test
    public void wordsAreTheBenchmarksPunctuationDropped() {
        assertEquals(Arrays.asList("שלום", "מה", "שלומך", "היום", "3", "ק", "מ"), Compare.words(" שלום, מה שלומך היום?! 3 ק\"מ "));
        assertEquals(Collections.emptyList(), Compare.words(" ... "));
    }

    @Test
    public void editsCountEachSubstitutionDeletionAndInsertion() {
        assertEquals(0, Compare.edits(Arrays.asList("a", "b"), Arrays.asList("a", "b")));
        assertEquals(1, Compare.edits(Arrays.asList("a", "b"), Arrays.asList("a", "c")));
        // היום left out, תודה added: two, as the site's word_error_rate counts them.
        assertEquals(2, Compare.edits(Compare.words("שלום, מה שלומך היום? אני בסדר גמור!"),
            Compare.words("שלום מה שלומך אני בסדר גמור תודה")));
        assertEquals(3, Compare.edits(Arrays.asList("a", "b", "c"), Collections.emptyList()));
        assertEquals(2, Compare.edits(Collections.emptyList(), Arrays.asList("a", "b")));
    }

    @Test
    public void textIsTheSegmentsJoined() throws Exception {
        JSONArray segments = new JSONArray()
            .put(new JSONObject().put("text", "שלום לכם."))
            .put(new JSONObject().put("text", "מה נשמע?"));
        assertEquals(Arrays.asList("שלום", "לכם", "מה", "נשמע"), Compare.words(Compare.text(segments)));
    }
}
