package fu.coreservice.controller;

import fu.coreservice.client.AiCoreClient;
import fu.coreservice.dto.ApiResponse;
import fu.coreservice.dto.admin.AdminAiUsageResponse;
import fu.coreservice.entity.User;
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

    @GetMapping
    public ApiResponse<AdminAiUsageResponse> report(
            @RequestParam(required = false) @DateTimeFormat(iso = DateTimeFormat.ISO.DATE) LocalDate start,
            @RequestParam(required = false) @DateTimeFormat(iso = DateTimeFormat.ISO.DATE) LocalDate end,
            @RequestParam(defaultValue = "day") String grain,
            @RequestParam(defaultValue = "month") String compare,
            @RequestParam(defaultValue = "0") int accountsPage,
            @RequestParam(defaultValue = "0") int sessionsPage,
            @RequestParam(required = false) Long sessionUser,
            @RequestParam(required = false) String feature
    ) {
        var result = aiCore.getAiUsage(start, end, grain, compare, accountsPage, sessionsPage, sessionUser, feature);
        var userIds = Stream.concat(result.accounts().items().stream(), result.sessions().items().stream())
                .map(AdminAiUsageResponse.Row::userId)
                .filter(Objects::nonNull)
                .map(AdminAiUsageController::parseUserId)
                .filter(Objects::nonNull)
                .distinct().toList();
        var names = users.findAllById(userIds).stream()
                .collect(Collectors.toMap(user -> user.getUserId().toString(), User::getUsername));
        return ApiResponse.<AdminAiUsageResponse>builder().success(true).data(result.withUsernames(names)).build();
    }

    private static Long parseUserId(String value) {
        try {
            return Long.valueOf(value);
        } catch (NumberFormatException ignored) {
            return null;
        }
    }
}
