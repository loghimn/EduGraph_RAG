package fu.coreservice.service.impl;

import fu.coreservice.client.AiCoreClient;
import fu.coreservice.dto.admin.AdminAiUsageResponse;
import fu.coreservice.dto.admin.OpenAiReportResponse;
import fu.coreservice.entity.Document;
import fu.coreservice.entity.User;
import fu.coreservice.repository.ChatSessionRepository;
import fu.coreservice.repository.DocumentRepository;
import fu.coreservice.repository.UserRepository;
import fu.coreservice.service.AdminAiReportService;
import lombok.RequiredArgsConstructor;
import org.springframework.stereotype.Service;

import java.time.LocalDate;
import java.util.Objects;
import java.util.stream.Collectors;
import java.util.stream.Stream;

@Service
@RequiredArgsConstructor
public class AdminAiReportServiceImpl implements AdminAiReportService {
    private final AiCoreClient aiCore;
    private final UserRepository users;
    private final DocumentRepository documents;
    private final ChatSessionRepository chatSessions;

    @Override
    public OpenAiReportResponse getOpenAiReport(LocalDate start, LocalDate end, boolean refresh) {
        return aiCore.getOpenAiReport(start, end, refresh);
    }

    @Override
    public AdminAiUsageResponse getAiUsage(LocalDate start, LocalDate end, String grain, String compare,
                                           int accountsPage, int sessionsPage, Long sessionUser,
                                           String feature, int documentsPage, Long documentUser) {
        var result = aiCore.getAiUsage(start, end, grain, compare, accountsPage, sessionsPage, sessionUser, feature, documentsPage, documentUser);
        var userIds = Stream.of(result.accounts(), result.sessions(), result.documents()).flatMap(page -> page.items().stream())
                .map(AdminAiUsageResponse.Row::userId)
                .filter(Objects::nonNull)
                .map(AdminAiReportServiceImpl::parseId)
                .filter(Objects::nonNull)
                .distinct().toList();
        var names = users.findAllById(userIds).stream()
                .collect(Collectors.toMap(user -> user.getUserId().toString(), User::getUsername));
        var documentIds = result.documents().items().stream().map(AdminAiUsageResponse.Row::documentId)
                .filter(Objects::nonNull).map(AdminAiReportServiceImpl::parseId).filter(Objects::nonNull).distinct().toList();
        var documentNames = documents.findAllById(documentIds).stream().filter(doc -> doc.getFileName() != null)
                .collect(Collectors.toMap(doc -> doc.getDocumentId().toString(), Document::getFileName));
        var sessionIds = result.sessions().items().stream().map(AdminAiUsageResponse.Row::sessionId)
                .filter(Objects::nonNull).map(AdminAiReportServiceImpl::parseId).filter(Objects::nonNull).distinct().toList();
        var sessionTitles = chatSessions.findAllById(sessionIds).stream()
                .filter(session -> session.getTitle() != null && !session.getTitle().isBlank())
                .collect(Collectors.toMap(session -> session.getSessionId().toString(), session -> session.getTitle()));
        return result.withNames(names, documentNames, sessionTitles);
    }

    private static Long parseId(String value) {
        try {
            return Long.valueOf(value);
        } catch (NumberFormatException ignored) {
            return null;
        }
    }
}
