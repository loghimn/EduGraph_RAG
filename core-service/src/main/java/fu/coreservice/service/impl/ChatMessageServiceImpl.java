package fu.coreservice.service.impl;

import fu.coreservice.service.ActivityAlertService;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import fu.coreservice.client.AiCoreClient;
import fu.coreservice.dto.ai.AiChatRequest;
import fu.coreservice.dto.chat.ChatRequest;
import fu.coreservice.entity.ChatMessageStatus;
import fu.coreservice.service.ChatMessageService;
import fu.coreservice.service.ChatSessionService;
import fu.coreservice.service.LearnerMasteryService;
import fu.coreservice.dto.chat.ChatSource;
import fu.coreservice.dto.chat.ChatTurn;
import fu.coreservice.utils.BoundedSseReader;
import lombok.RequiredArgsConstructor;
import lombok.extern.slf4j.Slf4j;
import org.springframework.http.client.ClientHttpResponse;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.web.servlet.mvc.method.annotation.StreamingResponseBody;
import org.springframework.web.context.request.NativeWebRequest;
import org.springframework.web.context.request.RequestContextHolder;
import org.springframework.web.context.request.ServletRequestAttributes;
import org.springframework.web.context.request.async.CallableProcessingInterceptor;
import org.springframework.web.context.request.async.WebAsyncUtils;
import java.util.concurrent.Callable;

import java.io.*;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import java.util.Map;
import fu.coreservice.dto.chat.ClarificationCandidate;
import fu.coreservice.entity.CitationType;

@Service
@RequiredArgsConstructor
@Slf4j
public class ChatMessageServiceImpl implements ChatMessageService {
    private static final int MAX_LINE_CHARS = 1 << 20;
    private static final int MAX_FRAME_CHARS = 4 << 20;
    private static final int MAX_ERROR_CHARS = 1_000;
    private static final String CLIENT_ERROR_PAYLOAD =
            "{\"error\":\"Unable to complete the answer. Please try again.\"}";
    public static final String ASYNC_INTERCEPTOR_KEY = ChatMessageServiceImpl.class.getName() + ".stream";
    private final ChatSessionService chatSessionService;
    private final AiCoreClient aiCoreClient;
    private final ObjectMapper objectMapper;

    private final ActivityAlertService alerts;
    private final LearnerMasteryService masteryService;
    private final fu.coreservice.service.CourseAiSettingsService courseSettings;
    private final fu.coreservice.service.CourseLearningAnalyticsService learningAnalytics;

    @Override
    @Transactional
    public StreamingResponseBody sendMessage(Long courseId, Long sessionId, ChatRequest request) {
        ChatTurn turn;
        if (courseId == null) {
            turn = chatSessionService.beginGlobalTurn(sessionId, request);
        } else {
            turn = chatSessionService.beginTurn(courseId, sessionId, request);
        }
        List<String> authorizedCourseIds = courseId == null
                ? chatSessionService.getGlobalChatCourseIds() : List.of(courseId.toString());
        var publicCatalog = courseId == null ? Map.<String, fu.coreservice.dto.ai.PublicChatCourse>of()
                : chatSessionService.getPublicChatCatalog();
        AiChatRequest aiRequest = AiChatRequest.builder()
                .courseId(courseId == null ? null : courseId.toString())
                .authorizedCourseIds(authorizedCourseIds)
                .publicCourses(publicCatalog)
                .courseNames(chatSessionService.getChatCourseNames(authorizedCourseIds))
                .courseSettingsByCourse(courseSettings.forChat(authorizedCourseIds))
                .knownConceptsByCourse(courseId == null ? masteryService.knownForChat(authorizedCourseIds) : Map.of(courseId.toString(), masteryService.knownConcepts(courseId)))
                .userId(turn.userId().toString()).message(request.getMessage())
                .sessionId(turn.sessionId().toString())
                .history(turn.history())
                .replyContext(turn.replyContext())
                .graphRelationship(request.getGraphRelationship() == null ? null : Map.of(
                        "source_id", request.getGraphRelationship().sourceId(), "target_id", request.getGraphRelationship().targetId()))
                .conceptIds(request.getConceptIds() == null ? null : new ArrayList<>(request.getConceptIds())).build();
        StreamExecution execution = new StreamExecution(turn, authorizedCourseIds, publicCatalog);
        if (RequestContextHolder.getRequestAttributes() instanceof ServletRequestAttributes attributes) {
            execution.mvcManaged = true;
            WebAsyncUtils.getAsyncManager(attributes.getRequest())
                    .registerCallableInterceptor(ASYNC_INTERCEPTOR_KEY, execution);
        }
        return output -> stream(execution, aiRequest, output);
    }

    private void stream(StreamExecution execution, AiChatRequest request, OutputStream output) {
        if (!execution.start()) return;
        try {
            ClientHttpResponse response = aiCoreClient.openChatStream(request);
            if (!execution.attach(response)) return;
            try (BoundedSseReader reader = new BoundedSseReader(new InputStreamReader(
                    response.getBody(), StandardCharsets.UTF_8), MAX_LINE_CHARS)) {
                String event = "message";
                StringBuilder data = new StringBuilder();
                int frameChars = 0;
                String line;
                while (!execution.isStopped() && (line = reader.readLine()) != null) {
                    if (!line.isEmpty()) {
                        // Count every field/comment, including separators, before appending.
                        if (line.length() + 1 > MAX_FRAME_CHARS - frameChars) {
                            throw new IOException("AI SSE frame exceeded size limit");
                        }
                        frameChars += line.length() + 1;
                    }
                    if (line.isEmpty()) {
                        frameChars = 0;
                        if (data.isEmpty()) {
                            event = "message";
                            continue;
                        }
                        String payload = data.substring(0, data.length() - 1);
                        if ("done".equals(event)) {
                            if (execution.complete()) writeEvent(output, event, payload);
                            return;
                        }
                        if (!execution.accept(event, payload)) return;
                        String clientPayload = switch (event) {
                            case "error" -> CLIENT_ERROR_PAYLOAD;
                            case "course_suggestions" -> objectMapper.writeValueAsString(execution.state.suggestions);
                            default -> payload;
                        };
                        writeEvent(output, event, clientPayload);
                        event = "message";
                        data.setLength(0);
                    } else if (line.startsWith("event:")) {
                        event = fieldValue(line);
                    } else if (line.startsWith("data:")) {
                        data.append(fieldValue(line)).append('\n');
                    } else if (line.startsWith(":")) {
                        writeBytes(output, (line + "\n\n").getBytes(StandardCharsets.UTF_8));
                    }
                }
                if (!execution.isStopped()) throw new IOException("AI stream closed before done");
            }
        } catch (ClientDisconnectedException e) {
            if (execution.deferInterruptedWorker()) return;
            execution.terminate(ChatMessageStatus.INTERRUPTED, "Response stream unavailable");
        } catch (Exception e) {
            if (execution.deferInterruptedWorker()) return;
            if (execution.isStopped()) return;
            log.warn("Chat stream failed. sessionId={}, errorType={}",
                    execution.turn.sessionId(), e.getClass().getSimpleName());
            execution.terminate(ChatMessageStatus.FAILED, truncateError(e.getMessage()));
            try {
                writeEvent(output, "error", CLIENT_ERROR_PAYLOAD);
                writeEvent(output, "done", "{}");
            } catch (IOException deliveryError) {
                log.info("Could not deliver chat error. sessionId={}", execution.turn.sessionId());
            }
        } finally {
            execution.closeUpstream();
            execution.finishIfNeeded();
        }
    }

    /** One request-scoped owner for state, upstream resources and terminal persistence. */
    private class StreamExecution implements CallableProcessingInterceptor {
        private final ChatTurn turn;
        private final StreamState state = new StreamState();
        private final long started = System.nanoTime();
        private ClientHttpResponse upstream;
        private Thread worker;
        private boolean stopped;
        private boolean finalized;
        private boolean mvcManaged;
        private boolean awaitingContainer;
        private final List<String> authorizedCourses;

        StreamExecution(ChatTurn turn, List<String> authorizedCourses, Map<String, fu.coreservice.dto.ai.PublicChatCourse> publicCourses) {
            this.turn = turn;
            this.authorizedCourses = List.copyOf(authorizedCourses);
            state.currentCourses = this.authorizedCourses;
            state.publicCourses = Map.copyOf(publicCourses);
        }

        synchronized boolean start() {
            if (stopped || finalized) return false;
            worker = Thread.currentThread();
            return true;
        }

        boolean attach(ClientHttpResponse response) {
            synchronized (this) {
                if (!stopped && !finalized) {
                    upstream = response;
                    return true;
                }
            }
            response.close(); // A response arriving after timeout must never be streamed.
            return false;
        }

        synchronized boolean isStopped() { return stopped || finalized; }

        synchronized boolean accept(String event, String payload) throws IOException {
            if (stopped || finalized) return false;
            acceptEvent(state, event, payload);
            return true;
        }

        synchronized boolean complete() throws IOException {
            if (deferInterruptedWorker()) return false;
            if (stopped || finalized) return false;
            if (!state.failed && !state.clarification && !state.sourcesReceived) {
                throw new IOException("AI stream ended without sources");
            }
            persist();
            return true;
        }

        void terminate(ChatMessageStatus status, String reason) {
            Thread running;
            synchronized (this) {
                if (stopped || finalized) return;
                stopped = true;
                state.status = status;
                state.error = truncateError(reason);
                state.failed = status == ChatMessageStatus.FAILED;
                // Only a successful clarify/done sequence removes the BOT placeholder.
                state.clarification = false;
                running = worker;
            }
            if (running != null && running != Thread.currentThread()) running.interrupt();
            try {
                finishIfNeeded();
            } finally {
                closeUpstream();
            }
        }

        void closeUpstream() {
            ClientHttpResponse response;
            synchronized (this) {
                response = upstream;
                upstream = null;
            }
            if (response != null) {
                try {
                    response.close();
                } catch (RuntimeException e) {
                    log.warn("Could not close AI stream. sessionId={}", turn.sessionId());
                }
            }
        }

        synchronized void finishIfNeeded() {
            if (!finalized && !(awaitingContainer && !stopped)) persist();
        }

        synchronized boolean deferInterruptedWorker() {
            // MVC cancels/interupts its Future BEFORE invoking handleTimeout or
            // handleError. Let that callback select the actual terminal cause.
            if (mvcManaged && !stopped && !finalized && Thread.currentThread().isInterrupted()) {
                awaitingContainer = true;
                return true;
            }
            return false;
        }

        private void persist() {
            int latency = (int) Math.min(Integer.MAX_VALUE, (System.nanoTime() - started) / 1_000_000);
            if (state.clarification) chatSessionService.finishClarification(turn, state.candidates, latency);
            else if (state.status == ChatMessageStatus.COMPLETED && !state.suggestions.isEmpty())
                chatSessionService.finishSuggestedTurn(turn, state.content.toString(), latency, state.suggestions);
            else chatSessionService.finishTurn(turn, state.content.toString(), state.status, truncateError(state.error),
                    latency, List.copyOf(state.sources), false);
            finalized = true; // Set only after the transactional call has committed.
            if (!state.clarification && state.status == ChatMessageStatus.COMPLETED && !state.targets.isEmpty()) {
                try { learningAnalytics.record(turn, state.targets, authorizedCourses); }
                catch (RuntimeException error) { log.warn("Could not record concept analytics. messageId={}, errorType={}",
                        turn.assistantMessageId(), error.getClass().getSimpleName()); }
            }
            if (state.status == ChatMessageStatus.FAILED) {
                alerts.repeatedSystemFailure("CHAT_GENERATE", "CHAT_MESSAGE");
            }
        }

        @Override
        public <T> Object handleTimeout(NativeWebRequest request, Callable<T> task) {
            terminate(ChatMessageStatus.FAILED, "MVC async streaming timeout");
            return RESULT_NONE; // Let MVC complete its normal timeout dispatch.
        }

        @Override
        public <T> Object handleError(NativeWebRequest request, Callable<T> task, Throwable error) {
            terminate(ChatMessageStatus.INTERRUPTED, "Response stream unavailable");
            return RESULT_NONE;
        }

        @Override
        public <T> void afterCompletion(NativeWebRequest request, Callable<T> task) {
            terminate(ChatMessageStatus.INTERRUPTED, "Async request completed before stream finished");
        }
    }

    private void acceptEvent(StreamState state, String event, String payload) throws IOException {
        JsonNode json = objectMapper.readTree(payload);
        if (json == null) {
            throw new IOException("Empty AI event");
        }
        switch (event) {
            case "course_suggestions" -> {
                if (state.failed || state.clarification || state.finalAnswer || state.sourcesReceived || !state.content.isEmpty()
                        || !state.suggestions.isEmpty() || !json.isArray() || json.isEmpty() || json.size() > 5) {
                    throw new IOException("Invalid course suggestions");
                }
                List<fu.coreservice.dto.chat.CourseSuggestion> suggestions = new ArrayList<>();
                Set<Long> seen = new HashSet<>();
                for (JsonNode row : json) {
                    Long id;
                    try { id = Long.valueOf(row.path("courseId").asText()); }
                    catch (NumberFormatException error) { throw new IOException("Invalid suggested course ID", error); }
                    var course = state.publicCourses.get(id.toString());
                    String subject = row.path("subject").asText("");
                    String question = row.path("question").asText("");
                    if (course == null || state.currentCourses.contains(id.toString()) || !seen.add(id) || subject.isBlank() || subject.length() > 500
                            || question.isBlank() || question.length() > 4000 || !row.path("conceptIds").isArray()
                            || row.path("conceptIds").isEmpty() || row.path("conceptIds").size() > 20) {
                        throw new IOException("Invalid course suggestions");
                    }
                    List<String> concepts = new ArrayList<>();
                    for (JsonNode concept : row.path("conceptIds")) {
                        if (!concept.isTextual() || concept.asText().isBlank() || concept.asText().length() > 200)
                            throw new IOException("Invalid suggested concept");
                        concepts.add(concept.asText());
                    }
                    fu.coreservice.dto.chat.ChatGraphRelationship relationship = null;
                    JsonNode edge = row.path("graphRelationship");
                    if (!edge.isMissingNode() && !edge.isNull()) {
                        String source = edge.path("sourceId").asText("");
                        String target = edge.path("targetId").asText("");
                        if (!concepts.contains(source) || !concepts.contains(target) || source.equals(target))
                            throw new IOException("Invalid suggested relationship");
                        relationship = new fu.coreservice.dto.chat.ChatGraphRelationship(source, target);
                    }
                    suggestions.add(new fu.coreservice.dto.chat.CourseSuggestion(id, course.name(), course.enrolled(),
                            subject, List.copyOf(concepts), relationship, question));
                }
                state.suggestions = List.copyOf(suggestions);
            }
            case "concepts" -> {
                if (state.failed || state.clarification || state.sourcesReceived || state.conceptsReceived || !json.isArray() || json.size() > 20) {
                    throw new IOException("Invalid concept metadata");
                }
                List<fu.coreservice.service.CourseLearningAnalyticsService.Target> targets = new ArrayList<>();
                for (JsonNode concept : json) {
                    String id = concept.path("id").asText("");
                    String name = concept.path("name").asText("");
                    String course = concept.path("course_id").asText("");
                    if (id.isBlank() || id.length() > 200 || name.isBlank() || name.length() > 255 || !course.matches("[1-9][0-9]{0,18}")) {
                        throw new IOException("Invalid concept metadata");
                    }
                    targets.add(new fu.coreservice.service.CourseLearningAnalyticsService.Target(id, name, course));
                }
                state.targets = List.copyOf(targets);
                state.conceptsReceived = true;
            }
            case "token" -> {
                if (state.failed || state.clarification || state.finalAnswer || !json.path("token").isTextual()) {
                    throw new IOException("Invalid token event");
                }
                state.content.append(json.get("token").textValue());
            }
            case "answer" -> {
                if (state.failed || state.clarification || state.finalAnswer || state.sourcesReceived || !json.path("content").isTextual()) {
                    throw new IOException("Invalid final answer");
                }
                state.content.setLength(0);
                state.content.append(json.get("content").textValue());
                state.finalAnswer = true;
            }
            case "sources" -> {
                if (state.failed || state.clarification || state.sourcesReceived || !json.isArray()) {
                    throw new IOException("Invalid sources event");
                }
                List<ChatSource> sources = new ArrayList<>();
                Set<Integer> numbers = new HashSet<>();
                for (JsonNode source : json) {
                    JsonNode citation = source.path("citation");
                    String chunkId = source.path("chunk_id").asText("");
                    if (!citation.isIntegralNumber() || !citation.canConvertToInt()
                            || citation.intValue() < 1 || !numbers.add(citation.intValue())
                            || chunkId.isBlank() || chunkId.length() > 100) {
                        throw new IOException("Invalid citation metadata");
                    }
                    JsonNode doc = source.get("doc_id");
                    Long documentId;
                    try {
                        documentId = doc == null || doc.isNull() ? null : Long.valueOf(doc.asText());
                    } catch (NumberFormatException e) {
                        throw new IOException("Invalid source document ID", e);
                    }
                    sources.add(new ChatSource(citation.intValue(), documentId, chunkId,
                            optionalInteger(source, "page"), optionalInteger(source, "index"),
                            source.path("text").asText(""), CitationType.valueOf(source.path("citation_type").asText("ANSWER_CONCEPT"))));
                }
                state.sources = sources;
                state.sourcesReceived = true;
            }
            case "clarify" -> {
                if (!state.content.isEmpty() || state.sourcesReceived || state.failed
                        || !json.path("candidates").isArray()) {
                    throw new IOException("Invalid clarification event");
                }
                if (json.path("candidates").isEmpty() || json.path("candidates").size() > 50) throw new IOException("Invalid candidate count");
                List<ClarificationCandidate> candidates = new ArrayList<>();
                for (JsonNode candidate : json.path("candidates")) {
                    String id = candidate.path("id").asText("");
                    String name = candidate.path("name").asText("");
                    if (id.isBlank() || id.length() > 200 || name.isBlank() || name.length() > 255) throw new IOException("Invalid candidate");
                    candidates.add(new ClarificationCandidate(id, name, candidate.path("course_id").asText(null), candidate.path("course_name").asText(null)));
                }
                state.candidates = List.copyOf(candidates);
                state.clarification = true;
            }
            case "error" -> {
                state.failed = true;
                state.status = ChatMessageStatus.FAILED;
                state.error = truncateError(json.path("error").asText("AI generation failed"));
            }
            default -> throw new IOException("Unsupported AI event: " + event);
        }
    }

    private Integer optionalInteger(JsonNode node, String field) throws IOException {
        JsonNode value = node.get(field);
        if (value == null || value.isNull()) return null;
        if (!value.isIntegralNumber() || !value.canConvertToInt()) {
            throw new IOException("Invalid source " + field);
        }
        return value.intValue();
    }

    private String fieldValue(String line) {
        String value = line.substring(line.indexOf(':') + 1);
        return value.startsWith(" ") ? value.substring(1) : value;
    }

    private String truncateError(String text) {
        if (text == null || text.length() <= MAX_ERROR_CHARS) return text;
        int end = MAX_ERROR_CHARS;
        if (Character.isHighSurrogate(text.charAt(end - 1)) && Character.isLowSurrogate(text.charAt(end))) end--;
        return text.substring(0, end);
    }

    private void writeEvent(OutputStream output, String event, String payload) throws ClientDisconnectedException {
        StringBuilder frame = new StringBuilder("event: ").append(event).append('\n');
        for (String line : payload.split("\n", -1)) {
            frame.append("data: ").append(line).append('\n');
        }
        frame.append('\n');
        writeBytes(output, frame.toString().getBytes(StandardCharsets.UTF_8));
    }

    private void writeBytes(OutputStream output, byte[] data) throws ClientDisconnectedException {
        try {
            output.write(data);
            output.flush();
        } catch (IOException e) {
            throw new ClientDisconnectedException(e);
        }
    }

    private static class ClientDisconnectedException extends IOException {
        ClientDisconnectedException(IOException cause) { super(cause); }
    }

    private static class StreamState {
        final StringBuilder content = new StringBuilder();
        List<ChatSource> sources = List.of();
        ChatMessageStatus status = ChatMessageStatus.COMPLETED;
        String error;
        boolean failed;
        boolean clarification;
        boolean sourcesReceived;
        boolean finalAnswer;
        List<ClarificationCandidate> candidates = List.of();
        boolean conceptsReceived;
        List<fu.coreservice.service.CourseLearningAnalyticsService.Target> targets = List.of();
        Map<String, fu.coreservice.dto.ai.PublicChatCourse> publicCourses = Map.of();
        List<String> currentCourses = List.of();
        List<fu.coreservice.dto.chat.CourseSuggestion> suggestions = List.of();
    }
}
