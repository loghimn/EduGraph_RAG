package fu.coreservice.utils;

import com.fasterxml.jackson.core.type.TypeReference;
import com.fasterxml.jackson.databind.ObjectMapper;
import fu.coreservice.dto.chat.CourseSuggestion;
import java.util.List;

/** Stores course suggestions as JSON in chat messages. */
public final class CourseSuggestionCodec {
    private static final ObjectMapper JSON = new ObjectMapper();
    private CourseSuggestionCodec() {}
    public static String encode(List<CourseSuggestion> suggestions) {
        try { return JSON.writeValueAsString(suggestions); }
        catch (Exception error) { throw new IllegalArgumentException("Invalid course suggestions", error); }
    }
    public static List<CourseSuggestion> decode(String value) {
        if (value == null || value.isBlank()) return List.of();
        try { return JSON.readValue(value, new TypeReference<List<CourseSuggestion>>() {}); }
        catch (Exception error) { return List.of(); }
    }
}
