package fu.coreservice.service;

import fu.coreservice.dto.PageResponse;
import fu.coreservice.dto.learningpath.CreateLearningPathRequest;
import fu.coreservice.dto.learningpath.LearningPathDetail;
import fu.coreservice.dto.learningpath.LearningPathSummary;
import fu.coreservice.dto.learningpath.UpdateLearningPathStepRequest;
import fu.coreservice.entity.LearningPathStatus;
import java.util.List;

public interface LearningPathService {
    record LearningCourse(Long courseId, String courseName, boolean canStudy, boolean isPublic) {}

    List<LearningCourse> listCourses();

    LearningPathDetail create(Long courseId, CreateLearningPathRequest request);

    PageResponse<LearningPathSummary> list(Long courseId, LearningPathStatus status, int page, int size);

    LearningPathDetail get(Long planId);

    LearningPathDetail updateStep(Long planId, Long stepId, UpdateLearningPathStepRequest request);
}
