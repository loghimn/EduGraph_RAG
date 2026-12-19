package fu.coreservice.service;

import fu.coreservice.exception.ErrorCode;

public interface MaskedAccessAudit {
    void observe(ErrorCode code, long id);
}
