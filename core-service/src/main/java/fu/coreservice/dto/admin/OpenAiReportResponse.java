package fu.coreservice.dto.admin;

import java.math.BigDecimal;
import java.time.LocalDate;
import java.time.OffsetDateTime;
import java.util.List;

public record OpenAiReportResponse(String source, String projectId, LocalDate start, LocalDate end,
        String timezone, OffsetDateTime fetchedAt, Metrics totals, List<Day> series,
        List<Model> models, List<CostItem> costItems, Comparison comparison) {
    public record Metrics(BigDecimal costUsd, long inputTokens, long cachedInputTokens,
                          long outputTokens, long totalTokens, long calls, Long unknownCalls) {}
    public record Day(LocalDate day, BigDecimal costUsd, long inputTokens, long cachedInputTokens,
                      long outputTokens, long totalTokens, long calls) {}
    public record Model(String model, long inputTokens, long cachedInputTokens,
                        long outputTokens, long totalTokens, long calls) {}
    public record CostItem(String lineItem, BigDecimal costUsd) {}
    public record Comparison(String status, OffsetDateTime trackedFrom, Metrics local, BigDecimal differenceUsd) {}
}
