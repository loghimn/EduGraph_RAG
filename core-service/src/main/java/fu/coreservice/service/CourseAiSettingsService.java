package fu.coreservice.service;

import fu.coreservice.dto.PageResponse;
import fu.coreservice.dto.ai.CourseAiSettings;

import java.util.List;
import java.util.Map;

public interface CourseAiSettingsService {
    void requireManager(Long courseId);

    PageResponse<CourseOption> listCourses(int page);

    CourseAiSettings get(Long courseId);

    CourseAiSettings save(Long courseId, CourseAiSettings request);

    /** Called only with the scope already authorized by ChatSessionService. */
    Map<String, CourseAiSettings> forChat(List<String> authorizedIds);

    record CourseOption(Long courseId, String courseName, Long instructorId,
                        String instructorName, String instructorEmail, boolean isPublic) {}
}
