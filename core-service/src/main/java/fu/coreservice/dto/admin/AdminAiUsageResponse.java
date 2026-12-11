package fu.coreservice.dto.admin;

import java.math.BigDecimal;
import java.time.LocalDate;
import java.time.OffsetDateTime;
import java.util.List;
import java.util.Map;

public record AdminAiUsageResponse(
        LocalDate start, LocalDate end, LocalDate asOf, Totals today, Totals month, Totals selected,
        List<Bucket> series, Bucket current, Bucket previous, Page accounts, Page sessions, Page documents,
        List<Feature> features, OffsetDateTime generatedAt, Sync sync
) {
    public AdminAiUsageResponse {
        if (documents == null) documents = new Page(List.of(), false);
        if (features == null) features = List.of();
    }

    public record Sync(String status, Integer retryAfterSeconds) {}

    public record Tokens(long input, long cachedInput, long output, long total, long unknownCalls) {}

    public record Costs(BigDecimal inputUsd, BigDecimal cachedInputUsd, BigDecimal outputUsd, long unknownCalls) {}

    public record Totals(BigDecimal costUsd, long calls, long unknownCalls, Tokens tokens, Costs costs) {}

    public record Feature(String feature, BigDecimal costUsd, long calls, long unknownCalls,
                          Tokens tokens, Costs costs) {}

    public record Bucket(LocalDate from, LocalDate to, BigDecimal costUsd, long calls, long unknownCalls,
                         Tokens tokens, Costs costs) {}

    public record Row(
            String userId, String username, String sessionId, String feature,
            BigDecimal costUsd, long calls, long unknownCalls, Tokens tokens, Costs costs,
            String documentId, String documentName, String sessionTitle
    ) {
        Row withNames(Map<String, String> names, Map<String, String> documentNames, Map<String, String> sessionTitles) {
            return new Row(userId, userId == null ? null : names.get(userId), sessionId, feature,
                    costUsd, calls, unknownCalls, tokens, costs, documentId,
                    documentId == null ? documentName : documentNames.getOrDefault(documentId, documentName),
                    sessionId == null ? sessionTitle : sessionTitles.getOrDefault(sessionId, sessionTitle));
        }
    }

    public record Page(List<Row> items, boolean hasMore) {
        Page withNames(Map<String, String> names, Map<String, String> documentNames, Map<String, String> sessionTitles) {
            return new Page(items.stream().map(row -> row.withNames(names, documentNames, sessionTitles)).toList(), hasMore);
        }
    }

    public AdminAiUsageResponse withNames(Map<String, String> names, Map<String, String> documentNames, Map<String, String> sessionTitles) {
        return new AdminAiUsageResponse(start, end, asOf, today, month, selected, series, current, previous,
                accounts.withNames(names, documentNames, sessionTitles), sessions.withNames(names, documentNames, sessionTitles),
                documents.withNames(names, documentNames, sessionTitles), features, generatedAt, sync);
    }
}
