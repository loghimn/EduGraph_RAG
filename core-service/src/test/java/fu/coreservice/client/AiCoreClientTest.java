package fu.coreservice.client;

import com.fasterxml.jackson.databind.ObjectMapper;
import fu.coreservice.config.AiCoreProperties;
import fu.coreservice.dto.ai.AiDocumentStatusResponse;
import fu.coreservice.dto.ai.AiIngestRequest;
import fu.coreservice.dto.ai.AiIngestResponse;
import fu.coreservice.exception.AiCoreException;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.CsvSource;
import org.springframework.core.io.ByteArrayResource;
import org.springframework.http.HttpMethod;
import org.springframework.http.HttpStatus;
import org.springframework.http.MediaType;
import org.springframework.test.web.client.MockRestServiceServer;
import org.springframework.web.client.RestClient;
import java.util.Map;
import java.net.InetSocketAddress;
import java.time.LocalDate;
import java.util.concurrent.atomic.AtomicReference;
import com.sun.net.httpserver.HttpServer;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.springframework.test.web.client.ExpectedCount.once;
import static org.springframework.test.web.client.match.MockRestRequestMatchers.content;
import static org.springframework.test.web.client.match.MockRestRequestMatchers.header;
import static org.springframework.test.web.client.match.MockRestRequestMatchers.method;
import static org.springframework.test.web.client.match.MockRestRequestMatchers.requestTo;
import static org.springframework.test.web.client.response.MockRestResponseCreators.withStatus;
import static org.springframework.test.web.client.response.MockRestResponseCreators.withSuccess;

class AiCoreClientTest {
    @Test void openAiReportForwardsDatesAndRefreshWithoutSendingAnAdminKeyFromJava() {
        server.expect(requestTo("http://localhost:8082/internal/openai-reports?start=2026-12-10&end=2026-12-10&refresh=true"))
                .andExpect(method(HttpMethod.GET)).andExpect(header("X-Internal-Key", "test-key"))
                .andRespond(withSuccess("""
                    {"source":"openai","projectId":"proj_test","start":"2026-12-10","end":"2026-12-10",
                     "timezone":"UTC","fetchedAt":"2026-12-11T12:00:00Z",
                     "totals":{"costUsd":0.123456789,"inputTokens":100,"cachedInputTokens":30,
                         "outputTokens":20,"totalTokens":120,"calls":2},
                     "series":[],"models":[],"costItems":[],
                     "comparison":{"status":"before_tracking","trackedFrom":null,"local":null,"differenceUsd":null}}
                    """, MediaType.APPLICATION_JSON));
        var result = client.getOpenAiReport(LocalDate.of(2026, 12, 10), LocalDate.of(2026, 12, 10), true);
        assertThat(result.projectId()).isEqualTo("proj_test");
        assertThat(result.totals().costUsd()).isEqualByComparingTo("0.123456789");
        assertThat(result.totals().totalTokens()).isEqualTo(120);
        assertThat(result.comparison().differenceUsd()).isNull();
        server.verify();
    }

    @Test
    void publishesReviewedDifficultyIncludingExplicitUnratedValue() throws Exception {
        var mapper = new ObjectMapper();
        var request = mapper.readValue("""
                {"review_id":"review-1","excluded_concepts":[],"excluded_edges":[],
                 "concept_difficulties":{"array":2,"tree":null}}
                """, fu.coreservice.dto.document.DocumentPublishRequest.class);
        server.expect(once(), requestTo("http://localhost:8082/documents/101/publish?course_id=26&user_id=4"))
                .andExpect(method(HttpMethod.POST))
                .andExpect(content().json("""
                    {"review_id":"review-1","excluded_concepts":[],"excluded_edges":[],
                     "concept_difficulties":{"array":2,"tree":null}}
                    """))
                .andRespond(withSuccess());
        client.publishDocument(101L, 26L, 4L, request);
        server.verify();
    }

    private MockRestServiceServer server;
    private AiCoreClient client;

    @BeforeEach
    void setUp() {
        AiCoreProperties properties = new AiCoreProperties();
        properties.setBaseUrl("http://localhost:8082");
        properties.setInternalKey("test-key");

        RestClient.Builder builder = RestClient.builder();
        server = MockRestServiceServer.bindTo(builder).build();
        // configureTimeouts=false để không thay ClientHttpRequestFactory của MockRestServiceServer
        client = new AiCoreClient(properties, builder, new ObjectMapper(), false);
    }

    @Test
    void draftUpdateForwardsReviewIdentityAndReturnsBackgroundAcknowledgement() {
        server.expect(requestTo("http://localhost:8082/documents/108/review/update?course_id=32&user_id=4"))
                .andExpect(method(HttpMethod.POST)).andExpect(header("X-Internal-Key", "test-key"))
                .andExpect(content().json("{\"review_id\":\"review-old\"}"))
                .andRespond(withSuccess("{\"status\":\"processing\"}", MediaType.APPLICATION_JSON));
        assertThat(client.updateDocumentDraft(108L, 32L, 4L,
                new fu.coreservice.dto.document.DocumentDraftUpdateRequest("review-old")))
                .containsEntry("status", "processing");
        server.verify();
    }

    @Test
    void usageReportForwardsFiltersAndReadsExactCosts() {
        var start = LocalDate.of(2026, 1, 1);
        var end = LocalDate.of(2026, 1, 15);
        server.expect(requestTo("http://localhost:8082/internal/ai-usage?start=2026-01-01&end=2026-01-15"
                        + "&grain=week&compare=quarter&accounts_page=1&sessions_page=2&documents_page=3&document_user=16&session_user=15&feature=chat"))
                .andExpect(method(HttpMethod.GET))
                .andExpect(header("X-Internal-Key", "test-key"))
                .andRespond(withSuccess("""
                        {"start":"2026-01-01","end":"2026-01-15","asOf":"2026-01-16",
                         "generatedAt":"2026-12-11T12:00:00Z","sync":{"status":"syncing","retryAfterSeconds":5},
                         "today":{"costUsd":0.000001485,"calls":1,"unknownCalls":0},
                         "series":[{"from":"2026-01-01","to":"2026-01-04","costUsd":0,"calls":0,"unknownCalls":0}],
                         "accounts":{"items":[{"userId":"15","feature":"chat","costUsd":0.002,"calls":3,
                                               "unknownCalls":1}],"hasMore":false},
                         "sessions":{"items":[{"userId":"15","sessionId":"18","costUsd":0.002,
                                              "calls":3,"unknownCalls":1}],"hasMore":false},
                         "documents":{"items":[{"userId":"15","documentId":"101","costUsd":0.002,
                                               "calls":3,"unknownCalls":1}],"hasMore":true}}
                        """, MediaType.APPLICATION_JSON));
        var report = client.getAiUsage(start, end, "week", "quarter", 1, 2, 15L, "chat", 3, 16L);
        assertThat(report.start()).isEqualTo(start);
        assertThat(report.sync().status()).isEqualTo("syncing");
        assertThat(report.sync().retryAfterSeconds()).isEqualTo(5);
        assertThat(report.generatedAt()).isNotNull();
        assertThat(report.today().costUsd()).isEqualByComparingTo("0.000001485");
        assertThat(report.series().getFirst().to()).isEqualTo(LocalDate.of(2026, 1, 4));
        assertThat(report.accounts().items().getFirst().feature()).isEqualTo("chat");
        assertThat(report.sessions().items().getFirst().unknownCalls()).isEqualTo(1);
        assertThat(report.documents().items().getFirst().documentId()).isEqualTo("101");
        assertThat(report.documents().hasMore()).isTrue();
        server.verify();
    }

    @Test
    void editorForwardsVersionActorAndTypedEdgeBody() {
        server.expect(requestTo("http://localhost:8082/courses/7/knowledge-graph/edges/a/b?expected_version=8"))
                .andExpect(method(HttpMethod.PUT)).andExpect(header("X-Actor-Id", "15"))
                .andExpect(header("X-Internal-Key", "test-key"))
                .andExpect(content().json("{\"source_id\":\"b\",\"target_id\":\"a\",\"note\":\"Correct direction\"}"))
                .andRespond(withSuccess("{\"graph_version\":9}", MediaType.APPLICATION_JSON));
        assertThat(client.mutateGraph(7L, 15L, GraphEditorAction.EDGE_UPDATE, "a", "b", 8L,
                Map.of("source_id", "b", "target_id", "a", "note", "Correct direction")).graphVersion())
                .isEqualTo(9L);
        server.verify();
    }

    @Test
    void graphReviewRoundTripsThePythonContractIncludingEvidenceAndReviewMetadata() throws Exception {
        String payload = """
                {"graph_version":8,"nodes":[{"id":"a","name":"Class","aliases":["Lop"],
                 "language":"vi","review_status":"CONFIRMED","origin":"MANUAL","difficulty":2}],
                 "edges":[{"source":"a","target":"b","status":"CONFIRMED","score":0.75,
                 "evidence":"Foundation","evidence_chunk_id":null,"note":"Reviewed",
                 "reviewed_by":"15","reviewed_at":1730000000000}]}
                """;
        server.expect(requestTo("http://localhost:8082/courses/7/knowledge-graph/review"))
                .andExpect(method(HttpMethod.GET)).andExpect(header("X-Actor-Id", "15"))
                .andRespond(withSuccess(payload, MediaType.APPLICATION_JSON));
        var snapshot = client.getGraphReview(7L, 15L);
        ObjectMapper mapper = new ObjectMapper();
        assertThat(mapper.readTree(mapper.writeValueAsBytes(snapshot))).isEqualTo(mapper.readTree(payload));
        server.verify();
    }


    @Test
    void pauseDocument_realTransportSupportsPatch() throws Exception {
        HttpServer upstream = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        AtomicReference<String> receivedMethod = new AtomicReference<>();
        AtomicReference<String> receivedKey = new AtomicReference<>();
        AtomicReference<String> receivedUri = new AtomicReference<>();
        upstream.createContext("/documents/10/pause", exchange -> {
            receivedMethod.set(exchange.getRequestMethod());
            receivedKey.set(exchange.getRequestHeaders().getFirst("X-Internal-Key"));
            receivedUri.set(exchange.getRequestURI().toString());
            exchange.sendResponseHeaders(200, -1);
            exchange.close();
        });
        upstream.start();
        try {
            AiCoreProperties properties = new AiCoreProperties();
            properties.setBaseUrl("http://127.0.0.1:" + upstream.getAddress().getPort());
            properties.setInternalKey("test-key");
            properties.setConnectTimeoutMs(2000);
            properties.setReadTimeoutMs(2000);
            AiCoreClient realClient = new AiCoreClient(properties, RestClient.builder(), new ObjectMapper());
            realClient.pauseDocument(10L, 1L, 7L);
            assertThat(receivedMethod.get()).isEqualTo("PATCH");
            assertThat(receivedKey.get()).isEqualTo("test-key");
            assertThat(receivedUri.get()).isEqualTo("/documents/10/pause?course_id=1&user_id=7");
        } finally {
            upstream.stop(0);
        }
    }

    @Test
    void pauseDocument_forwardsStopCommandAndOwnership() {
        server.expect(requestTo("http://localhost:8082/documents/10/pause?course_id=1&user_id=7"))
                .andExpect(method(HttpMethod.PATCH))
                .andExpect(header("X-Internal-Key", "test-key"))
                .andRespond(withSuccess("{\"status\":\"paused\"}", MediaType.APPLICATION_JSON));
        client.pauseDocument(10L, 1L, 7L);
        server.verify();
    }

    @Test
    void archiveConcept_forwardsDeleteVersionAndTrustedActor() {
        server.expect(requestTo("http://localhost:8082/courses/7/knowledge-graph/concepts/concept-a?expected_version=8"))
                .andExpect(method(HttpMethod.DELETE))
                .andExpect(header("X-Internal-Key", "test-key"))
                .andExpect(header("X-Actor-Id", "15"))
                .andRespond(withSuccess("{\"status\":\"ARCHIVED\"}", MediaType.APPLICATION_JSON));
        assertThat(client.conceptLifecycle(7L, 15L, "concept-a", "archive", 8L).get("status"))
                .isEqualTo("ARCHIVED");
        server.verify();
    }

    @Test
    void restoreConcept_relaysCycleConflict() {
        server.expect(requestTo("http://localhost:8082/courses/7/knowledge-graph/concepts/concept-a/restore?expected_version=8"))
                .andExpect(method(HttpMethod.POST))
                .andRespond(withStatus(HttpStatus.CONFLICT).contentType(MediaType.APPLICATION_JSON)
                        .body("{\"detail\":{\"message\":\"Cycle conflict\"}}"));
        assertThatThrownBy(() -> client.conceptLifecycle(7L, 15L, "concept-a", "restore", 8L))
                .isInstanceOf(AiCoreException.class)
                .satisfies(thrown -> {
                    AiCoreException ex = (AiCoreException) thrown;
                    assertThat(ex.getDetail()).isEqualTo("Cycle conflict");
                    assertThat(ex.getHttpStatus()).isEqualTo(409);
                    assertThat(ex.getBody()).containsEntry("detail", Map.of("message", "Cycle conflict"));
                });
        server.verify();
    }

    @ParameterizedTest
    @CsvSource(value = {
            "{\"detail\":{\"message\":42}}|{message=42}",
            "{\"detail\":{\"reason\":\"Conflict\"}}|{reason=Conflict}",
            "{\"detail\":[\"Conflict\"]}|[Conflict]",
            "{\"detail\":\"Conflict\"}|Conflict"
    }, delimiter = '|')
    void errorDetail_preservesFallbackForOtherValues(String body, String expectedDetail) {
        server.expect(requestTo("http://localhost:8082/courses/7/knowledge-graph"))
                .andRespond(withStatus(HttpStatus.CONFLICT).contentType(MediaType.APPLICATION_JSON).body(body));
        assertThatThrownBy(() -> client.getKnowledgeGraph(7L))
                .isInstanceOf(AiCoreException.class)
                .satisfies(thrown -> assertThat(((AiCoreException) thrown).getDetail()).isEqualTo(expectedDetail));
        server.verify();
    }

    @Test
    void triggerIngest_sendsInternalKeyAndSnakeCaseBody() {
        server.expect(once(), requestTo("http://localhost:8082/ingest"))
                .andExpect(method(HttpMethod.POST))
                .andExpect(header("X-Internal-Key", "test-key"))
                .andExpect(content().json("""
                        {"document_id":"10","course_id":"3","user_id":"7","filename":"bai1.pdf"}
                        """))
                .andRespond(withSuccess("{\"status\":\"processing\"}", MediaType.APPLICATION_JSON));

        AiIngestResponse response = client.triggerIngest(AiIngestRequest.builder()
                .documentId("10")
                .courseId("3")
                .userId("7")
                .filename("bai1.pdf")
                .build());

        assertThat(response.getStatus()).isEqualTo("processing");
        server.verify();
    }

    @Test
    void triggerIngest_mapsPythonErrorStatusAndDetail() {
        server.expect(once(), requestTo("http://localhost:8082/ingest"))
                .andRespond(withStatus(HttpStatus.FORBIDDEN)
                        .contentType(MediaType.APPLICATION_JSON)
                        .body("{\"detail\":\"Permission denied: user is not course owner\"}"));

        assertThatThrownBy(() -> client.triggerIngest(AiIngestRequest.builder()
                        .documentId("10").courseId("3").userId("7").filename("bai1.pdf").build()))
                .isInstanceOf(AiCoreException.class)
                .satisfies(thrown -> {
                    AiCoreException ex = (AiCoreException) thrown;
                    assertThat(ex.getHttpStatus()).isEqualTo(403);
                    assertThat(ex.getDetail()).contains("Permission denied");
                });
        server.verify();
    }

    @Test
    void getDocumentStatus_parsesSnakeCaseResponse() {
        server.expect(once(), requestTo("http://localhost:8082/documents/10/status?course_id=3"))
                .andExpect(method(HttpMethod.GET))
                .andExpect(header("X-Internal-Key", "test-key"))
                .andRespond(withSuccess("""
                        {"document_id":"10","course_id":"3","status":"DONE","progress":null,"error":null}
                        """, MediaType.APPLICATION_JSON));

        AiDocumentStatusResponse response = client.getDocumentStatus(10L, 3L);

        assertThat(response.getStatus()).isEqualTo("DONE");
        assertThat(response.getDocumentId()).isEqualTo("10");
        server.verify();
    }

    @Test
    void storeDocumentFile_sendsMultipartWithKey() {
        server.expect(once(), requestTo("http://localhost:8082/documents/10/file"))
                .andExpect(method(HttpMethod.POST))
                .andExpect(header("X-Internal-Key", "test-key"))
                .andExpect(content().contentTypeCompatibleWith(MediaType.MULTIPART_FORM_DATA))
                .andRespond(withSuccess("{\"status\":\"stored\"}", MediaType.APPLICATION_JSON));

        client.storeDocumentFile(10L, "bai1.pdf", MediaType.APPLICATION_PDF,
                new ByteArrayResource("%PDF-1.4 fake".getBytes()));

        server.verify();
    }
}
