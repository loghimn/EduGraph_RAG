package fu.coreservice.dto.admin;

import java.math.BigDecimal;
import java.time.LocalDate;
import java.util.List;
import java.util.Map;

public record AdminAiUsageResponse(
        LocalDate start, LocalDate end, LocalDate asOf, Totals today, Totals month, Totals selected,
        List<Bucket> series, Bucket current, Bucket previous, Page accounts, Page sessions
) {
    public record Totals(BigDecimal costUsd, long calls, long unknownCalls) {}

    public record Bucket(LocalDate from, LocalDate to, BigDecimal costUsd, long calls, long unknownCalls) {}

    public record Row(
            String userId, String username, String sessionId, String feature,
            BigDecimal costUsd, long calls, long unknownCalls
    ) {
        Row withUsername(Map<String, String> names) {
            return new Row(userId, userId == null ? null : names.get(userId), sessionId, feature, costUsd, calls, unknownCalls);
        }
    }

    public record Page(List<Row> items, boolean hasMore) {
        Page withUsernames(Map<String, String> names) {
            return new Page(items.stream().map(row -> row.withUsername(names)).toList(), hasMore);
        }
    }

    public AdminAiUsageResponse withUsernames(Map<String, String> names) {
        return new AdminAiUsageResponse(start, end, asOf, today, month, selected, series, current, previous,
                accounts.withUsernames(names), sessions.withUsernames(names));
    }
}
