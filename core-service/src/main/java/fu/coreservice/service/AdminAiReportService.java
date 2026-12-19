package fu.coreservice.service;

import fu.coreservice.dto.admin.AdminAiUsageResponse;
import fu.coreservice.dto.admin.OpenAiReportResponse;

import java.time.LocalDate;

public interface AdminAiReportService {
    AdminAiUsageResponse getAiUsage(LocalDate start, LocalDate end, String grain, String compare,
                                    int accountsPage, int sessionsPage, Long sessionUser,
                                    String feature, int documentsPage, Long documentUser);

    OpenAiReportResponse getOpenAiReport(LocalDate start, LocalDate end, boolean refresh);
}
