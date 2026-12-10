package fu.coreservice.dto.ai;

import com.fasterxml.jackson.annotation.JsonIgnoreProperties;
import com.fasterxml.jackson.annotation.JsonProperty;
import lombok.AllArgsConstructor;
import lombok.Builder;
import lombok.Getter;
import lombok.NoArgsConstructor;
import lombok.Setter;

import java.util.List;
import java.util.Map;

/**
 * Body gửi tới POST /chat của Python (snake_case theo ChatRequest của FastAPI).
 */
@Getter
@Setter
@Builder
@NoArgsConstructor
@AllArgsConstructor
@JsonIgnoreProperties(ignoreUnknown = true)
public class AiChatRequest {

    @JsonProperty("course_id")
    private String courseId;

    @JsonProperty("authorized_course_ids")
    private List<String> authorizedCourseIds;

    @JsonProperty("course_names")
    private Map<String, String> courseNames;

    @JsonProperty("known_concepts_by_course")
    private Map<String, List<String>> knownConceptsByCourse;

    @JsonProperty("course_settings_by_course")
    private Map<String, CourseAiSettings> courseSettingsByCourse;

    @JsonProperty("public_courses")
    private Map<String, PublicChatCourse> publicCourses;

    @JsonProperty("user_id")
    private String userId;

    @JsonProperty("session_id")
    private String sessionId;

    private String message;

    @JsonProperty("concept_ids")
    private List<String> conceptIds;

    @JsonProperty("graph_relationship")
    private Map<String, String> graphRelationship;

    private List<AiChatHistoryMessage> history;

    @JsonProperty("reply_context")
    private List<AiChatHistoryMessage> replyContext;
}
