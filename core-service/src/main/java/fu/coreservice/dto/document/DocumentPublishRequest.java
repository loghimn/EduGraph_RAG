package fu.coreservice.dto.document;

import com.fasterxml.jackson.annotation.JsonProperty;
import com.fasterxml.jackson.databind.annotation.JsonDeserialize;
import jakarta.validation.constraints.NotBlank;
import jakarta.validation.constraints.NotNull;
import jakarta.validation.constraints.Size;
import jakarta.validation.constraints.Min;
import jakarta.validation.constraints.Max;
import java.util.List;
import java.util.Map;

public record DocumentPublishRequest(
        @JsonProperty("review_id") @NotBlank String reviewId,
        @JsonProperty("excluded_concepts") @NotNull @Size(max = 10000) List<String> excludedConcepts,
        @JsonProperty("excluded_edges") @NotNull @Size(max = 100000) List<String> excludedEdges,
        @JsonProperty("concept_difficulties") @Size(max = 10000)
        @JsonDeserialize(contentUsing = DifficultyValueDeserializer.class)
        @tools.jackson.databind.annotation.JsonDeserialize(contentUsing = DifficultyValueDeserializer.Jackson3.class)
        Map<String, @Min(1) @Max(5) Integer> conceptDifficulties) {
    public DocumentPublishRequest {
        if (conceptDifficulties == null) conceptDifficulties = Map.of();
    }
}
