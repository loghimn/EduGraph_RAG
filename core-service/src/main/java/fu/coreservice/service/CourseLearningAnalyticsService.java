package fu.coreservice.service;

import fu.coreservice.dto.chat.ChatTurn;

import java.time.LocalDateTime;
import java.util.List;

public interface CourseLearningAnalyticsService {
    void record(ChatTurn turn, List<Target> targets, List<String> authorizedCourses);

    Report report(Long courseId, int days);

    record Target(String id, String name, String courseId) {}

    record ConceptStats(String conceptId, String name, long queries, long learners,
                        long repeatLearners, long negativeFeedback, long inProgress, long mastered) {}

    record Report(int days, LocalDateTime generatedAt, List<ConceptStats> concepts) {}
}
