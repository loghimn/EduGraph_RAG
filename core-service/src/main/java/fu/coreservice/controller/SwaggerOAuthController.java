package fu.coreservice.controller;

import fu.coreservice.config.SwaggerOAuthCondition;
import fu.coreservice.security.SwaggerOAuthLogin;
import io.swagger.v3.oas.annotations.Hidden;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import lombok.RequiredArgsConstructor;
import org.springframework.context.annotation.Conditional;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

import java.io.IOException;

@Hidden
@RestController
@Conditional(SwaggerOAuthCondition.class)
@RequiredArgsConstructor
public class SwaggerOAuthController {
    private final SwaggerOAuthLogin login;

    @GetMapping("/api/auth/google/authorize")
    public void authorize(@RequestParam(value = "state", required = false) String state,
                          HttpServletRequest request, HttpServletResponse response) throws IOException {
        response.sendRedirect(login.startGoogleLogin(state, request, response));
    }
}
