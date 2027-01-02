package ai.ivrit.app;

import android.os.Bundle;
import android.webkit.CookieManager;
import androidx.activity.EdgeToEdge;
import com.getcapacitor.BridgeActivity;

public class MainActivity extends BridgeActivity {
    /** Whether the app is on screen: a transcript then shows in it, not as a notification. */
    static volatile boolean visible;

    @Override
    public void onResume() {
        super.onResume();
        visible = true;
        Usage.resumed(this);
    }

    @Override
    public void onPause() {
        visible = false;
        Usage.paused();
        super.onPause();
    }

    @Override
    public void onCreate(Bundle savedInstanceState) {
        registerPlugin(IvritNativePlugin.class);
        // The page's theme first (Capacitor sets it too, but only in super.onCreate):
        // EdgeToEdge.enable makes the window, and made under the launch theme it
        // kept that theme's title bar - "ivrit.ai" on the splash drawable, its ע
        // cut off - above the page.
        setTheme(R.style.AppTheme_NoActionBar);
        // Behind the system bars on every Android version, as Android 15 does by
        // default: the page keeps clear of them (env(safe-area-inset-*), which
        // Capacitor's SystemBars passes through).
        EdgeToEdge.enable(this);
        super.onCreate(savedInstanceState);
        // The app (app.ivrit.ai) calls Communicator (communicator.ivrit.ai) with
        // its session cookie. Same site, so first-party in a browser; allowed
        // explicitly here so no WebView version's stricter reading breaks
        // sign-in.
        CookieManager.getInstance().setAcceptThirdPartyCookies(getBridge().getWebView(), true);
    }
}
