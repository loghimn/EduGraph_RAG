package fu.coreservice.controller;

import fu.coreservice.service.AdminAiReportService;
import fu.coreservice.dto.ApiResponse;
import fu.coreservice.dto.admin.OpenAiReportResponse;
import lombok.RequiredArgsConstructor;
import org.springframework.format.annotation.DateTimeFormat;
import org.springframework.security.access.prepost.PreAuthorize;
import org.springframework.web.bind.annotation.*;
import java.time.LocalDate;

@RestController
@RequestMapping("/api/admin/openai-reports")
@PreAuthorize("hasRole('ADMIN')")
@RequiredArgsConstructor
public class AdminOpenAiReportsController {
    private final AdminAiReportService reports;

    @GetMapping
    public ApiResponse<OpenAiReportResponse> report(
            @RequestParam(required = false) @DateTimeFormat(iso = DateTimeFormat.ISO.DATE) LocalDate start,
            @RequestParam(required = false) @DateTimeFormat(iso = DateTimeFormat.ISO.DATE) LocalDate end,
            @RequestParam(defaultValue = "false") boolean refresh) {
        return ApiResponse.<OpenAiReportResponse>builder().success(true).data(reports.getOpenAiReport(start, end, refresh)).build();
    }
}
