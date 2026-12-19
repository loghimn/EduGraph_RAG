package fu.coreservice.persistence;

import fu.coreservice.dto.ai.CourseAiSettings;
import fu.coreservice.entity.Course;
import fu.coreservice.entity.SystemSettings;
import fu.coreservice.entity.User;
import fu.coreservice.exception.AppException;
import fu.coreservice.exception.ErrorCode;
import fu.coreservice.repository.CourseRepository;
import fu.coreservice.repository.SystemSettingsRepository;
import fu.coreservice.repository.UserRepository;
import lombok.RequiredArgsConstructor;
import org.springframework.data.domain.Page;
import org.springframework.data.domain.Pageable;
import org.springframework.stereotype.Component;

import java.util.List;
import java.util.Optional;

@Component
@RequiredArgsConstructor
public class CourseAiSettingsStore {
    private final SystemSettingsRepository settings;
    private final CourseRepository courses;
    private final UserRepository users;

    public User requireUser(String email) {
        return users.findByEmail(email).orElseThrow(() -> new AppException(ErrorCode.USER_NOT_FOUND));
    }

    public Course requireCourse(Long courseId) {
        return courses.findById(courseId).orElseThrow(() -> new AppException(ErrorCode.COURSE_NOT_FOUND));
    }

    public Page<Course> listTeachingCourses(Long adminId, Pageable pageable) {
        return courses.findTeachingCourses(adminId, true, pageable);
    }

    public Optional<SystemSettings> findSettings(Long courseId) {
        return settings.findByCourse_CourseId(courseId);
    }

    public List<SystemSettings> findSettingsForCourses(List<Long> courseIds) {
        return settings.findByCourse_CourseIdIn(courseIds);
    }

    public SystemSettings saveSettings(Long courseId, User actor, CourseAiSettings request) {
        // Serialize first-time creation as well as updates for the same course.
        Course course = courses.findLockedSettingsCourse(courseId)
                .orElseThrow(() -> new AppException(ErrorCode.COURSE_NOT_FOUND));
        SystemSettings row = findSettings(courseId).orElseGet(() -> SystemSettings.builder().course(course).build());
        row.setSimilarityThreshold(request.similarityThreshold());
        row.setTraversalDepth(request.traversalDepth());
        row.setPromptTemplate(request.promptTemplate().trim());
        row.setUpdatedBy(actor);
        return settings.saveAndFlush(row);
    }
}
