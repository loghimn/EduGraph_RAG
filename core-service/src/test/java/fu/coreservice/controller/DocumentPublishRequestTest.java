package fu.coreservice.controller;

import fu.coreservice.dto.document.DocumentDraftUpdateRequest;
import fu.coreservice.dto.document.DocumentPublishRequest;
import fu.coreservice.service.DocumentReviewService;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

import java.util.ArrayList;
import java.util.List;
import java.util.Map;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

class DocumentPublishRequestTest {
    private final List<DocumentPublishRequest> published = new ArrayList<>();
    private MockMvc mvc;

    @BeforeEach
    void setup() {
        DocumentReviewService reviews = new DocumentReviewService() {
            @Override
            public Map<String, Object> preview(Long courseId, Long documentId) { return Map.of(); }
            @Override
            public Map<String, Object> updateDraft(Long courseId, Long documentId, DocumentDraftUpdateRequest request) { return Map.of(); }
            @Override
            public void publish(Long courseId, Long documentId, DocumentPublishRequest request) {
                assertThat(courseId).isEqualTo(26L);
                assertThat(documentId).isEqualTo(101L);
                published.add(request);
            }
        };
        mvc = MockMvcBuilders.standaloneSetup(new DocumentController(null, reviews)).build();
    }

    private String body(String difficulties) {
        return """
                {"review_id":"r1","excluded_concepts":[],"excluded_edges":[],
                 "concept_difficulties":%s}
                """.formatted(difficulties);
    }

    @ParameterizedTest
    @ValueSource(strings = {"2.5", "2.0", "-2.5", "2e0", "true", "\"2\"", "2147483648"})
    void rejectsFractionalTokensBeforeCallingPublication(String value) throws Exception {
        mvc.perform(post("/api/document/course/26/documents/101/publish")
                        .contentType(MediaType.APPLICATION_JSON).content(body("{\"array\":" + value + "}")))
                .andExpect(status().isBadRequest());
        assertThat(published).isEmpty();
    }

    @Test
    void preservesIntegerRatingsAndExplicitNull() throws Exception {
        mvc.perform(post("/api/document/course/26/documents/101/publish")
                        .contentType(MediaType.APPLICATION_JSON).content(body("{\"array\":2,\"tree\":null,\"basic\":1,\"advanced\":5}")))
                .andExpect(status().isOk());
        assertThat(published).hasSize(1);
        assertThat(published.getFirst().conceptDifficulties()).containsEntry("array", 2)
                .containsEntry("tree", null).containsEntry("basic", 1).containsEntry("advanced", 5);
    }

    @Test
    void internalJacksonMapperAlsoRejectsFractionalDifficultyWithoutChangingOtherIntegerFields() throws Exception {
        var mapper = new com.fasterxml.jackson.databind.ObjectMapper();
        assertThatThrownBy(() -> mapper.readValue(body("{\"array\":2.5}"), DocumentPublishRequest.class))
                .isInstanceOf(com.fasterxml.jackson.databind.JsonMappingException.class);
        assertThat(mapper.readValue("2.5", Integer.class)).isEqualTo(2);
    }

    @ParameterizedTest
    @ValueSource(strings = {"0", "6"})
    void preservesRangeValidation(String value) throws Exception {
        mvc.perform(post("/api/document/course/26/documents/101/publish")
                        .contentType(MediaType.APPLICATION_JSON).content(body("{\"array\":" + value + "}")))
                .andExpect(status().isBadRequest());
        assertThat(published).isEmpty();
    }

    @Test
    void missingDifficultyMapRemainsBackwardCompatible() throws Exception {
        mvc.perform(post("/api/document/course/26/documents/101/publish")
                        .contentType(MediaType.APPLICATION_JSON).content("""
                            {"review_id":"r1","excluded_concepts":[],"excluded_edges":[]}
                            """))
                .andExpect(status().isOk());
        assertThat(published.getFirst().conceptDifficulties()).isEmpty();
    }
}
