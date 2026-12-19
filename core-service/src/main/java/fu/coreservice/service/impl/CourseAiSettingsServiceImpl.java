package fu.coreservice.service.impl;

import fu.coreservice.dto.PageResponse;
import fu.coreservice.dto.ai.CourseAiSettings;
import fu.coreservice.entity.Course;
import fu.coreservice.entity.SystemSettings;
import fu.coreservice.entity.User;
import fu.coreservice.entity.UserRole;
import fu.coreservice.exception.AppException;
import fu.coreservice.exception.ErrorCode;
import fu.coreservice.persistence.CourseAiSettingsStore;
import fu.coreservice.service.CourseAiSettingsService;
import fu.coreservice.utils.SecurityUtils;
import lombok.RequiredArgsConstructor;
import org.springframework.data.domain.PageRequest;
import org.springframework.data.domain.Sort;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

@Service
@RequiredArgsConstructor
public class CourseAiSettingsServiceImpl implements CourseAiSettingsService {
    private static final int COURSE_PAGE_SIZE = 50;
    private final CourseAiSettingsStore store;

    @Override
    @Transactional(readOnly = true)
    public PageResponse<CourseOption> listCourses(int page) {
        User user = requireAdmin();
        if (page < 0) throw new AppException(ErrorCode.INVALID_REQUEST);
        var result = store.listTeachingCourses(user.getUserId(), PageRequest.of(page, COURSE_PAGE_SIZE, Sort.by("courseId")));
        return PageResponse.<CourseOption>builder()
                .content(result.map(c -> new CourseOption(c.getCourseId(), c.getCourseName(),
                        c.getUser().getUserId(), c.getUser().getUsername(), c.getUser().getEmail(), c.isPublic())).getContent())
                .page(page).size(COURSE_PAGE_SIZE).totalElements(result.getTotalElements()).totalPages(result.getTotalPages())
                .first(result.isFirst()).last(result.isLast()).build();
    }

    private User requireAdmin() {
        User user = store.requireUser(SecurityUtils.getCurrentUserEmail());
        if (!Boolean.TRUE.equals(user.getIsActive()) || !user.isApprovalSatisfied() || user.getRole() != UserRole.ADMIN)
            throw new AppException(ErrorCode.ACCESS_DENIED);
        return user;
    }

    private User settingsAdmin(Long courseId) {
        User actor = requireAdmin();
        Course course = store.requireCourse(courseId);
        if (course.isNotebook()) throw new AppException(ErrorCode.ACCESS_DENIED);
        return actor;
    }

    @Override
    public void requireManager(Long courseId) {
        User user = store.requireUser(SecurityUtils.getCurrentUserEmail());
        Course course = store.requireCourse(courseId);
        if (!Boolean.TRUE.equals(user.getIsActive()) || !user.isApprovalSatisfied() || !(user.getRole() == UserRole.ADMIN
                || user.getRole() == UserRole.INSTRUCTOR && course.getUser().getUserId().equals(user.getUserId()))) {
            throw new AppException(ErrorCode.ACCESS_DENIED);
        }
    }

    @Override
    @Transactional(readOnly = true)
    public CourseAiSettings get(Long courseId) {
        settingsAdmin(courseId);
        return store.findSettings(courseId).map(this::view).orElse(CourseAiSettings.defaults());
    }

    @Override
    @Transactional
    public CourseAiSettings save(Long courseId, CourseAiSettings request) {
        User actor = settingsAdmin(courseId);
        return view(store.saveSettings(courseId, actor, request));
    }

    @Override
    @Transactional(readOnly = true)
    public Map<String, CourseAiSettings> forChat(List<String> authorizedIds) {
        if (authorizedIds.isEmpty()) return Map.of();
        Map<String, CourseAiSettings> result = new LinkedHashMap<>();
        store.findSettingsForCourses(authorizedIds.stream().map(Long::valueOf).toList())
                .forEach(row -> result.put(row.getCourse().getCourseId().toString(), view(row)));
        return result;
    }

    private CourseAiSettings view(SystemSettings row) {
        return new CourseAiSettings(row.getSimilarityThreshold(), row.getTraversalDepth(),
                row.getPromptTemplate() == null ? "" : row.getPromptTemplate());
    }
}
