package fu.coreservice.service.impl;

import fu.coreservice.exception.ErrorCode;
import fu.coreservice.repository.ChatMessageRepository;
import fu.coreservice.repository.ChatSessionRepository;
import fu.coreservice.repository.LearningPathPlanRepository;
import fu.coreservice.service.ActivityAlertService;
import fu.coreservice.service.MaskedAccessAudit;
import lombok.RequiredArgsConstructor;
import org.springframework.stereotype.Service;

@Service
@RequiredArgsConstructor
public class MaskedAccessAuditImpl implements MaskedAccessAudit {
    private final ActivityAlertService alerts;
    private final ChatSessionRepository sessions;
    private final LearningPathPlanRepository plans;
    private final ChatMessageRepository messages;

    @Override
    public void observe(ErrorCode code, long id) {
        switch (code) {
            case CHAT_MESSAGE_NOT_FOUND -> {
                if (messages.existsById(id)) alerts.accessDenied("CHAT_MESSAGE");
            }
            case CHAT_SESSION_NOT_FOUND -> {
                if (sessions.existsById(id)) alerts.accessDenied("CHAT_SESSION");
            }
            case LEARNING_PATH_NOT_FOUND -> {
                if (plans.existsById(id)) alerts.accessDenied("LEARNING_PATH");
            }
            default -> {}
        }
    }
}
