// Ten request lines, each with an enable of its own. "One of them asks" can
// be true or false in so many ways that the machine passes the limit for
// full conditions. They stop at the inputs of the state machine then, and
// the "||" of all lines is one of these: a signal without a name.
module many_requests (
    input        clk,
    input        rst,
    input  [9:0] req,
    input  [9:0] en,
    input        done,
    output       busy
);
    localparam [1:0] IDLE = 2'd0, SERVE = 2'd1, PAUSE = 2'd2;

    reg [1:0] state;

    assign busy = state == SERVE;

    always @(posedge clk)
        if (rst)
            state <= IDLE;
        else
            case (state)
                IDLE:
                    if (req[0] && en[0] || req[1] && en[1] ||
                        req[2] && en[2] || req[3] && en[3] ||
                        req[4] && en[4] || req[5] && en[5] ||
                        req[6] && en[6] || req[7] && en[7] ||
                        req[8] && en[8] || req[9] && en[9])
                        state <= SERVE;
                SERVE: if (done) state <= PAUSE;
                default: state <= IDLE;
            endcase
endmodule
