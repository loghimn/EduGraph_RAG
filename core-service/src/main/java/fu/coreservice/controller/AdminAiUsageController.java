package fu.coreservice.controller;

import fu.coreservice.dto.ApiResponse;
import fu.coreservice.dto.admin.AdminAiUsageResponse;
import fu.coreservice.service.AdminAiReportService;
import lombok.RequiredArgsConstructor;
import org.springframework.format.annotation.DateTimeFormat;
import org.springframework.security.access.prepost.PreAuthorize;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

import java.time.LocalDate;

@RestController
@RequestMapping("/api/admin/ai-usage")
@PreAuthorize("hasRole('ADMIN')")
@RequiredArgsConstructor
public class AdminAiUsageController {
    private final AdminAiReportService reports;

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
        return ApiResponse.<AdminAiUsageResponse>builder().success(true)
                .data(reports.getAiUsage(start, end, grain, compare, accountsPage, sessionsPage, sessionUser,
                        feature, documentsPage, documentUser))
                .build();
    }
}
