package fu.coreservice.controller;

import fu.coreservice.client.AiCoreClient;
import fu.coreservice.dto.ApiResponse;
import fu.coreservice.dto.admin.AdminAiUsageResponse;
import fu.coreservice.entity.User;
import fu.coreservice.entity.Document;
import fu.coreservice.repository.DocumentRepository;
import fu.coreservice.repository.ChatSessionRepository;
import fu.coreservice.repository.UserRepository;
import lombok.RequiredArgsConstructor;
import org.springframework.format.annotation.DateTimeFormat;
import org.springframework.security.access.prepost.PreAuthorize;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

import java.time.LocalDate;
import java.util.Objects;
import java.util.stream.Collectors;
import java.util.stream.Stream;

@RestController
@RequestMapping("/api/admin/ai-usage")
@PreAuthorize("hasRole('ADMIN')")
@RequiredArgsConstructor
public class AdminAiUsageController {
    private final AiCoreClient aiCore;
    private final UserRepository users;
    private final DocumentRepository documents;
    private final ChatSessionRepository chatSessions;

    @GetMapping
    public ApiResponse<AdminAiUsageResponse> report(
            @RequestParam(required = false) @DateTimeFormat(iso = DateTimeFormat.ISO.DATE) LocalDate start,
            @RequestParam(required = false) @DateTimeFormat(iso = DateTimeFormat.ISO.DATE) LocalDate end,
            @RequestParam(defaultValue = "day") String grain,
            @RequestParam(defaultValue = "month") String compare,
            @RequestParam(defaultValue = "0") int accountsPage,
            @RequestParam(defaultValue = "0") int sessionsPage,
            @RequestParam(required = false) Long sessionUser,
            @RequestParam(required = false) String feature,
            @RequestParam(defaultValue = "0") int documentsPage,
            @RequestParam(required = false) Long documentUser
    ) {
        var result = aiCore.getAiUsage(start, end, grain, compare, accountsPage, sessionsPage, sessionUser, feature, documentsPage, documentUser);
        var userIds = Stream.of(result.accounts(), result.sessions(), result.documents()).flatMap(page -> page.items().stream())
                .map(AdminAiUsageResponse.Row::userId)
                .filter(Objects::nonNull)
                .map(AdminAiUsageController::parseUserId)
                .filter(Objects::nonNull)
                .distinct().toList();
        var names = users.findAllById(userIds).stream()
                .collect(Collectors.toMap(user -> user.getUserId().toString(), User::getUsername));
        var documentIds = result.documents().items().stream().map(AdminAiUsageResponse.Row::documentId)
                .filter(Objects::nonNull).map(AdminAiUsageController::parseUserId).filter(Objects::nonNull).distinct().toList();
        var documentNames = documents.findAllById(documentIds).stream().filter(doc -> doc.getFileName() != null)
                .collect(Collectors.toMap(doc -> doc.getDocumentId().toString(), Document::getFileName));
        var sessionIds = result.sessions().items().stream().map(AdminAiUsageResponse.Row::sessionId)
                .filter(Objects::nonNull).map(AdminAiUsageController::parseUserId).filter(Objects::nonNull).distinct().toList();
        var sessionTitles = chatSessions.findAllById(sessionIds).stream()
                .filter(session -> session.getTitle() != null && !session.getTitle().isBlank())
                .collect(Collectors.toMap(session -> session.getSessionId().toString(), session -> session.getTitle()));
        return ApiResponse.<AdminAiUsageResponse>builder().success(true).data(result.withNames(names, documentNames, sessionTitles)).build();
    }

    private static Long parseUserId(String value) {
        try {
            return Long.valueOf(value);
        } catch (NumberFormatException ignored) {
            return null;
        }
    }
}
