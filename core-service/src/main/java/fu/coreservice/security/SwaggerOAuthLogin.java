package fu.coreservice.security;

import fu.coreservice.config.SwaggerOAuthCondition;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletRequestWrapper;
import jakarta.servlet.http.HttpServletResponse;
import org.springframework.context.annotation.Conditional;
import org.springframework.security.oauth2.client.registration.ClientRegistrationRepository;
import org.springframework.security.oauth2.client.web.DefaultOAuth2AuthorizationRequestResolver;
import org.springframework.security.oauth2.core.endpoint.OAuth2AuthorizationRequest;
import org.springframework.stereotype.Component;

@Component
@Conditional(SwaggerOAuthCondition.class)
public class SwaggerOAuthLogin {
    private final DefaultOAuth2AuthorizationRequestResolver resolver;
    private final LoginAuthorizationRequestRepository authorizationRequests;

    public SwaggerOAuthLogin(ClientRegistrationRepository registrations, LoginAuthorizationRequestRepository authorizationRequests) {
        this.resolver = new DefaultOAuth2AuthorizationRequestResolver(registrations, "/oauth2/authorization");
        this.authorizationRequests = authorizationRequests;
    }

    public String startGoogleLogin(String state, HttpServletRequest request, HttpServletResponse response) {
        // The explicit-registration overload defaults {action} to "authorize".
        // Always use the login callback, regardless of a caller-supplied action.
        var loginRequest = new HttpServletRequestWrapper(request) {
            @Override
            public String getParameter(String name) {
                return "action".equals(name) ? "login" : super.getParameter(name);
            }
        };
        var resolved = resolver.resolve(loginRequest, "google");
        if (resolved == null) {
            throw new IllegalStateException("Google authorization request is unavailable");
        }
        var authorizationRequest = OAuth2AuthorizationRequest.from(resolved).attributes(attributes -> {
            attributes.put(LoginAuthorizationRequestRepository.SWAGGER_MODE, true);
            attributes.put(LoginAuthorizationRequestRepository.SWAGGER_STATE, state == null ? "" : state);
        }).build();
        authorizationRequests.saveAuthorizationRequest(authorizationRequest, request, response);
        return authorizationRequest.getAuthorizationRequestUri();
    }
}
